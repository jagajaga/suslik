#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Install, extend and check an installation. Run it as ./install from the checkout.

    sudo ./install                   a fresh checkout: the guided setup, as on the setup page (questions here,
                                     HTTPS address, install, the QR code to pair the apps; setup_terminal.py)
    ./install --manual               the installer's own questions instead (a local install, no public address)
    ./install                        an installed checkout: its questions again, the answers given are the defaults
    ./install --answers FILE         no questions (CI, re-runs); see config/install.answers.example.env
    ./install check                  only test this machine (Docker, memory, disk, ports)
    ./install telegram-id            find your Telegram id: message the bot, the id is printed
    ./install module list            modules, whether each is on, and what it needs
    ./install module add NAME        switch a module on (asks for what it needs)
    ./install module remove NAME     switch it off (its data stays)
    ./install module login NAME      the interactive sign-in a module needs (telegram, google;
                                     whatsapp --number N: the Google account of another number)
    ./install doctor [NAME]          check the installation, or one module
    ./install secret KEY             set one secret (typed hidden) and apply it
    ./install set KEY=VALUE...       change settings: checked against config/instance.example.env, the file
                                     backed up first, only the services that read them restarted; no builds
    ./install auth local|domain      change how the web panel is reached
    ./install auth totp              enrol a second factor for the portal without e-mail
    ./install status                 what is running and where the web panel is

Safe to run again: answers already given are the defaults, generated passwords are kept,
and nothing is deleted. It never prints a secret; values you type for one are not echoed.
It refuses to touch a checkout whose config/instance.env says STACK_LAYOUT=legacy.

Python 3.9+ standard library only. Design: docs/PACKAGING.md §12, guide: docs/INSTALL.md.
"""
from __future__ import annotations

import fcntl
import getpass
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import ai_models  # noqa: E402  (which models an API key can use; the orders are config/models.json)
import pins  # noqa: E402  (the pinned images, read from stack/compose.yml and the Dockerfiles)
import images_lock  # noqa: E402  (a release's own images, pinned by digest)
import build_inputs  # noqa: E402  (what a locally built image is built from: skip a build that changes nothing)
import subscription_signin  # noqa: E402  (whether a ChatGPT sign-in can be stored yet)
import job_view  # noqa: E402  (what a scheduled job is doing: the words doctor, the apps and health share)
import openclaw_version  # noqa: E402  (the OpenClaw an image holds against the one the state was written by)
CONFIG = os.path.join(ROOT, "config")
INSTANCE_ENV = os.path.join(CONFIG, "instance.env")
EXAMPLE_ENV = os.path.join(CONFIG, "instance.example.env")
SECRETS_ENV = os.path.join(ROOT, "secrets.env")
SECRETS_TEMPLATE = os.path.join(ROOT, "secrets.template.env")

MIN_DOCKER, MIN_COMPOSE = (24, 0), (2, 20)
CONTAINER_UID = 1000                      # the gateway image's own user; files must be its
LOCAL_EMBEDDER_MIN_RAM_MB = 3800            # the core and the graph's embedder (~2 GB); below it the graph is off
FORBIDDEN = set('"$\\`')                 # config/instance.env has no quoting rules for these
SECRET_NAME = re.compile(r"(_KEY|_TOKEN|_SECRET|_PASSWORD|_PASSPHRASE)(_[A-Z0-9]+)?$")


class Stop(Exception):
    """A problem the person has to fix; the message says how."""


# ============================================================================ pure pieces

# -- names --------------------------------------------------------------------------------

def _unique(items) -> list[str]:
    seen, out = set(), []
    for item in items:
        item = item.strip()
        if item and item.lower() not in seen:
            seen.add(item.lower())
            out.append(item)
    return out


def derive_identity(display_name: str, nicknames: list[str] | None = None,
                    other_name: str = "") -> dict[str, str]:
    """The seven name settings from one display name ("Alex Example").

    The five lists are different sets on purpose (docs/PACKAGING.md §3); this fills each
    with the forms that follow from the name, the same name as people write it in another
    alphabet when the owner gives it (other_name: "Алекс Пример"; it is never guessed), and
    the nicknames given."""
    words = [w for w in re.split(r"\s+", display_name.strip()) if w]
    if not words:
        raise Stop("the owner's name is empty")
    for text in [display_name, other_name, *(nicknames or [])]:
        if FORBIDDEN & set(text) or "," in text or "=" in text:
            raise Stop("the name may not contain \" $ \\ ` , or =")
    first = words[0]
    full = " ".join(words)
    parts = _unique(words)
    other_words = [w for w in re.split(r"\s+", (other_name or "").strip()) if w]
    other_full = " ".join(other_words)
    other_parts = _unique(other_words)
    nick = _unique(nicknames or [])
    long_enough = lambda ws: [w for w in ws if len(w) >= 2]                      # noqa: E731
    lower = lambda ws: [w.lower() for w in ws]                                   # noqa: E731
    return {
        "OWNER_NAME": full,
        "OWNER_FIRST_NAME": first,
        "OWNER_GRAPH_FORMS": ",".join(_unique(lower([full, other_full] + parts + other_parts))),
        "OWNER_NICKNAMES": ",".join(_unique(lower(long_enough(parts + other_parts) + nick))),
        "OWNER_EMAIL_NAMES": ",".join(_unique(lower([full, other_full, first] + other_parts[:1]))),
        "OWNER_ALIASES": ",".join(_unique(long_enough(parts + other_parts) + nick)),
        "OWNER_MENTION_WORDS": ",".join(_unique(long_enough(parts + other_parts))),
    }


# -- machine ------------------------------------------------------------------------------
def parse_version(text: str) -> tuple[int, ...]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(g) for g in m.groups(default="0")) if m else ()


def sizing(ram_mb: int, disk_free_gb: float, installed: bool = False) -> dict:
    """The graph database's memory for this machine, and whether it is big enough at all.

    The core needs roughly: gateway 0.6-1 GB, Memgraph (the whole graph in memory, up to
    MEMGRAPH_MEMORY_LIMIT_MB; its container may use MEMGRAPH_MEM_LIMIT), the graph server 0.4 GB,
    everything else 0.3 GB. Below 2 GB it does not fit. The graph's embedder (voyage-4-nano) adds
    about 2 GB: below 3.8 GB the graph is off (graph_state) and the rest runs.

    Disk: a first install needs room for the images (about 8 GB). Once installed (`installed`: this checkout
    has its settings and secrets), the images are on the disk already and running the installer again must
    still work, so a full disk is a warning, not a stop."""
    out = {"errors": [], "warnings": [], "settings": {}}
    if ram_mb < 1900:
        out["errors"].append(f"{ram_mb} MB of memory: the core needs at least 2 GB (4 GB recommended)")
        return out
    if ram_mb < LOCAL_EMBEDDER_MIN_RAM_MB:
        graph, ceiling, browser = "512", "1g", "0"
        out["warnings"].append(f"{ram_mb} MB of memory: the knowledge graph is off on this machine, because its "
                               "embedder needs 4 GB or more of memory. The assistant, the vault and notes work; "
                               "the assistant's browser is left out (GATEWAY_BROWSER=0). Add swap, and expect "
                               "slow imports")
    elif ram_mb < 7600:
        graph, ceiling, browser = "1024", "2g", "1"
    elif ram_mb < 15500:
        graph, ceiling, browser = "2048", "3g", "1"
    else:
        graph, ceiling, browser = "4096", "6g", "1"
    out["settings"] = {"MEMGRAPH_MEMORY_LIMIT_MB": graph, "MEMGRAPH_MEM_LIMIT": ceiling,
                       "GATEWAY_BROWSER": browser, "BROWSER_ENABLED": "on" if browser == "1" else "off"}
    if disk_free_gb < 10 and installed:
        out["warnings"].append(f"{disk_free_gb:.0f} GB free: enough to run what is installed; free at least 10 GB "
                               "before updates or new modules bring more images")
    elif disk_free_gb < 10:
        out["errors"].append(f"{disk_free_gb:.0f} GB free: the images alone need about 8 GB; free at least 10 GB")
    elif disk_free_gb < 20:
        out["warnings"].append(f"{disk_free_gb:.0f} GB free is enough to start; a few years of chats, mail "
                               "and the graph want 20 GB or more")
    return out


def pick_stack_net(taken: list[str], wanted: str = "10.213.7") -> str:
    """First three octets for the stack's networks that no existing Docker network overlaps."""
    import ipaddress
    nets = []
    for cidr in taken:
        try:
            nets.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            pass
    for cand in [wanted] + [f"10.213.{n}" for n in range(8, 250)]:
        block = ipaddress.ip_network(f"{cand}.0/24")
        if not any(block.overlaps(n) for n in nets if n.version == 4):
            return cand
    raise Stop("no free 10.213.x.0/24 range for the stack's networks; set STACK_NET yourself")


# -- settings files -----------------------------------------------------------------------
def env_value(value: str) -> str:
    if FORBIDDEN & set(value) or "\n" in value:
        raise Stop(f"a setting may not contain \" $ \\ ` or a line break: {value[:20]!r}...")
    return f'"{value}"' if re.search(r"[\s,=#]", value) else value


def parse_env(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if m:
            value = m.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            out[m.group(1)] = value
    return out


def merge_env(text: str, updates: dict[str, str], quote=env_value) -> str:
    """`text` with each key of `updates` set: replaced in place where the key exists (comments
    and order are kept), appended otherwise."""
    left = dict(updates)
    lines = []
    for line in text.splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=", line)
        if m and m.group(1) in left:
            lines.append(f"{m.group(1)}={quote(left.pop(m.group(1)))}")
        else:
            lines.append(line)
    if left:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [f"{k}={quote(v)}" for k, v in left.items()]
    return "\n".join(lines) + "\n"


# Secrets whose names do not end like one (secrets.template.env lists them): they go to secrets.env too.
SECRET_NAMES = ("GOOGLE_OAUTH_CLIENT_ID", "TG_API_ID", "TG_API_HASH")


def is_secret(key: str) -> bool:
    return bool(SECRET_NAME.search(key)) or key in SECRET_NAMES


def split_answers(answers: dict[str, str]) -> tuple[dict, dict, dict]:
    """(installer options, settings, secrets) from an answers file. Installer options are the
    lower-case-free keys the installer itself reads; they are not written anywhere."""
    options = {k: answers[k] for k in OPTION_KEYS if k in answers}
    rest = {k: v for k, v in answers.items() if k not in OPTION_KEYS}
    return (options, {k: v for k, v in rest.items() if not is_secret(k)},
            {k: v for k, v in rest.items() if is_secret(k)})


# SETUP_CODE is here so that a file carrying one has it dropped: clients never send it (and it is never stored).
OPTION_KEYS = ("DATA_ROOT", "OWNER_NAME_OTHER_SCRIPT", "OWNER_EXTRA_NICKNAMES", "START", "WAIT_SECONDS", "SKIP_CHECKS", "SETUP_CODE")

# -- what a fresh install starts from -------------------------------------------------------
def fresh_settings(root: str, data_root: str, uid: int, gid: int, docker_gid: str) -> dict[str, str]:
    """Values for a new config/instance.env: the example's placeholders for other people's
    accounts are emptied, every data path sits under one directory."""
    data = os.path.join(data_root, "data")
    return {
        "OWNER_EMAILS": "", "OWNER_EMAIL_LOCALPART_HINTS": "", "OWNER_IDENTIFIERS": "",
        "GMAIL_ACCOUNTS": "", "GOOGLE_PRIMARY_ACCOUNT": "", "DOMAIN": "",
        "PROJECT_ROOT": root, "VAULT_HOST_DIR": os.path.join(data_root, "vault"), "DATA_DIR": data,
        "WHATSAPP_DATA_DIR": os.path.join(data, "whatsapp"),
        "TELEGRAM_BACKUP_DIR": os.path.join(data, "telegram-backup"),
        "MEETING_SYNC_DATA": os.path.join(data, "meeting-sync"), "MEETING_SYNC_URL": "",
        "MEDIA_S3_ENV": os.path.join(data, "media", "config", "media.env"),
        "OBSIDIAN_DIR": "", "AUTH_GATEWAY_DIR": "", "STATIC_SITE_ROOT": "", "LIGHTRAG_ENV_FILE": "",
        "BACKUP_REMOTE": "", "BACKUP_MIRROR": "", "BACKUP_HOSTNAME": "bot",
        "RCLONE_BIN": "rclone", "PUID": str(uid), "PGID": str(gid), "DOCKER_GID": docker_gid,
        "COMPOSE_PROJECT_NAME": "mybot", "STACK_LAYOUT": "hardened", "MODULES": "auth",
        "AUTH_MODE": "local", "EDGE_BIND": "127.0.0.1",
        # the extraction LLM (GRAPH_LLM_*, GRAPH_MCP_LLM_*) is decided by graph_defaults, from the keys
        # the new install has
        # a new vault is small; the sync module's safety floor is for an established one
        "RECONCILE_MIN_FS_FILES": "1",
        # a new graph starts in day-key mode (feeder.py): every day not yet in the graph is sent, whenever it arrives
        "FEEDER_WATERMARK_MODE": "daykey",
    }


# Which releases this server takes (docs/UPDATES.md "Channels"): stable (full releases) or upstream (every build of main).
UPDATE_CHANNELS = ("stable", "upstream")
# How circles takes its genesis (config/instance.example.env; frontdesk/genesis.py app_path): app = in the app, one tap
# (trust on first use); terminal or empty = through ./install module login circles only. Written on the host only.
CIRCLES_ENROL_VALUES = ("", "app", "terminal")


def validate_settings(s: dict[str, str]) -> list[str]:
    """Problems that would make the stack unsafe or unable to start."""
    errors = []
    if s.get("TELEGRAM_OWNER_ID", "") and not re.fullmatch(r"\d{4,15}", s["TELEGRAM_OWNER_ID"]):
        errors.append("TELEGRAM_OWNER_ID must be your numeric Telegram id (./install telegram-id finds it), "
                      "or empty for no Telegram")
    if not s.get("OWNER_NAME"):
        errors.append("OWNER_NAME is empty")
    tz = s.get("OWNER_TZ", "")
    if not re.fullmatch(r"[A-Za-z_]+(/[A-Za-z0-9_+-]+){0,2}", tz):
        errors.append(f"OWNER_TZ must be an IANA time zone such as Europe/London (got {tz!r})")
    mode, bind = s.get("AUTH_MODE", "local"), s.get("EDGE_BIND", "127.0.0.1")
    if mode not in ("local", "domain"):
        errors.append("AUTH_MODE must be local or domain")
    if s.get("UPDATE_CHANNEL", "stable") not in UPDATE_CHANNELS:
        errors.append("UPDATE_CHANNEL must be stable or upstream")
    if s.get("CIRCLES_ENROL", "") not in CIRCLES_ENROL_VALUES:
        errors.append("CIRCLES_ENROL must be app, terminal or empty")
    if bind not in ("127.0.0.1", "::1", "localhost") and mode != "domain":
        errors.append("EDGE_BIND other than 127.0.0.1 needs AUTH_MODE=domain: local mode is one "
                      "password over plain HTTP and must not face a network")
    if mode == "domain" and not s.get("DOMAIN"):
        errors.append("AUTH_MODE=domain needs DOMAIN")
    unknown = set(csv(s.get("MODULES", ""))) - set(MODULES)
    if unknown:
        errors.append(f"unknown module(s): {', '.join(sorted(unknown))}")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", s.get("COMPOSE_PROJECT_NAME", "")):
        errors.append("COMPOSE_PROJECT_NAME must be lower-case letters, digits, - or _")
    for key in ("PROJECT_ROOT", "VAULT_HOST_DIR", "DATA_DIR"):
        if not os.path.isabs(s.get(key, "")):
            errors.append(f"{key} must be an absolute path")
    if s.get("AI_PROVIDER", "") not in ("",) + AI_PROVIDERS:
        errors.append(f"AI_PROVIDER must be one of: {', '.join(AI_PROVIDERS)}")
    elif s.get("AI_PROVIDER", "") not in ("",) + offered_providers():
        errors.append("bad value for AI_PROVIDER: " + subscription_signin.CHATGPT_UNAVAILABLE)
    if s.get("AI_MONTHLY_LIMIT_USD", "") and not re.fullmatch(r"[1-9]\d{0,6}", s["AI_MONTHLY_LIMIT_USD"]):
        errors.append("AI_MONTHLY_LIMIT_USD must be a whole number of dollars, 1 or more (or empty for no limit)")
    errors += import_cap_errors(s.get("MEMORY_IMPORT_CAP", ""), s.get("AI_PROVIDER", ""))
    name = s.get("SUSLIK_PUBLIC_NAME", "")
    if name:
        if not re.fullmatch(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}", name):
            errors.append(f"SUSLIK_PUBLIC_NAME must be a lower-case host name (got {name!r})")
        elif "suslik" not in csv(s.get("MODULES", "")):
            errors.append("SUSLIK_PUBLIC_NAME needs the suslik module (MODULES=suslik)")
    if s.get("SETUP_PAGE_ORIGIN", "") and not re.fullmatch(r"https://[a-z0-9.-]+(:\d+)?", s["SETUP_PAGE_ORIGIN"]):
        errors.append("SETUP_PAGE_ORIGIN must be an origin such as https://host (no path)")
    errors += embedding_errors(s)
    if s.get("GRAPH_MCP_LLM_PROVIDER", "") not in ("", "openai", "anthropic", "claude-subscription"):
        errors.append("GRAPH_MCP_LLM_PROVIDER must be openai, anthropic or claude-subscription (the graph server's "
                      "extraction model)")
    tls = s.get("SUSLIK_TLS", "")
    if tls not in ("", "acme", "external"):
        errors.append("SUSLIK_TLS must be acme or external")
    elif tls == "external":
        port = s.get("SUSLIK_HTTP_PORT", "")
        if not (port.isdigit() and 1024 <= int(port) <= 65535):
            errors.append("SUSLIK_TLS=external needs SUSLIK_HTTP_PORT between 1024 and 65535")
    errors += port_clashes(s)
    return errors


def fallback_name(name: str) -> str:
    """<prefix>-a-b-c-d.sslip.io <-> <prefix>-a-b-c-d.nip.io (the same address under the other wildcard
    service; the install's name prefix is optional); else ''."""
    m = re.fullmatch(r"((?:[a-z0-9]{4,16}-)?[0-9]+(?:-[0-9]+){3})\.(sslip|nip)\.io", name)
    return f"{m.group(1)}.{'nip' if m.group(2) == 'sslip' else 'sslip'}.io" if m else ""


def public_settings(s: dict[str, str]) -> dict[str, str]:
    """What the public name's proxy needs, derived from SUSLIK_PUBLIC_NAME and SUSLIK_TLS."""
    name = s.get("SUSLIK_PUBLIC_NAME", "")
    out = {"SUSLIK_FALLBACK_NAME": fallback_name(name) if s.get("SUSLIK_TLS", "") != "external" else ""}
    if name and s.get("SUSLIK_TLS", "") == "external":
        out["PUBLIC_HTTP_BIND"] = f"127.0.0.1:{s.get('SUSLIK_HTTP_PORT', '')}"
        # Behind a TLS terminator the proxy serves plain HTTP only; its HTTPS port has nothing to answer, so it
        # gets no fixed host port (Docker picks a free one): a fixed one met the auth proxy's 8443.
        out["PUBLIC_HTTPS_BIND"] = "127.0.0.1:"
    return out


# ── Published ports ─────────────────────────────────────────────────────────────────────────────
# Every host port the stack publishes is decided here: `edge` (profile auth) and `public-edge` (profile
# public) in stack/compose.yml, which tests/test_ports.py holds to this model. Two services never get the
# same port on the same address, whichever modules are on: a module switched on later (the auth proxy
# comes with Telegram, for one) must not find its port taken.
EDGE_FIRST_PORT, EDGE_LAST_PORT, EDGE_HTTPS_OFFSET = 8080, 8100, 363
ANY_ADDRESS = ("", "0.0.0.0", "::")


def split_bind(bind: str) -> tuple[str, str]:
    """'127.0.0.1:8443' -> ('127.0.0.1', '8443'); '443' -> ('', '443'), every address; '127.0.0.1:' -> a port
    Docker picks."""
    address, _, port = bind.rpartition(":")
    return address, port


def published_ports(s: dict[str, str]) -> dict[str, list[tuple[str, str]]]:
    """(host address, host port) of each port every service that can publish one with these settings would
    publish, as compose interpolates their `ports`. The auth proxy counts while its module is off, and the public
    name's proxy whenever there is a public name."""
    bind = s.get("EDGE_BIND") or "127.0.0.1"
    out = {"edge": [(bind, s.get("EDGE_HTTP_PORT") or "8080"), (bind, s.get("EDGE_HTTPS_PORT") or "8443")]}
    if s.get("SUSLIK_PUBLIC_NAME"):
        out["public-edge"] = [split_bind(s.get("PUBLIC_HTTP_BIND") or "80"), split_bind(s.get("PUBLIC_HTTPS_BIND") or "443")]
    return out


def _same_address(a: str, b: str) -> bool:
    a, b = ("127.0.0.1" if x == "localhost" else x for x in (a, b))
    return a == b or a in ANY_ADDRESS or b in ANY_ADDRESS


def port_clashes(s: dict[str, str]) -> list[str]:
    """One line for each host port two of the stack's published ports would share."""
    ports = [(svc, addr, port) for svc, binds in published_ports(s).items() for addr, port in binds if port]
    errors = []
    for i, (svc, addr, port) in enumerate(ports):
        for other, oaddr, oport in ports[i + 1:]:
            if port == oport and _same_address(addr, oaddr):
                errors.append(f"{svc} and {other} would both publish port {port}"
                              + ("" if svc != other else " twice") + ": give one of them another port "
                              "(EDGE_HTTP_PORT, EDGE_HTTPS_PORT, SUSLIK_HTTP_PORT)")
    return errors


def edge_ports(s: dict[str, str], free=lambda port: True) -> dict[str, str]:
    """The auth proxy's two ports: the first pair from EDGE_FIRST_PORT on that is `free` on this machine and
    that no other service of the stack publishes."""
    taken = {p for svc, binds in published_ports(s).items() if svc != "edge" for _, p in binds if p}
    port = EDGE_FIRST_PORT
    while port < EDGE_LAST_PORT and not (free(port) and str(port) not in taken
                                         and str(port + EDGE_HTTPS_OFFSET) not in taken):
        port += 1
    return {"EDGE_HTTP_PORT": str(port), "EDGE_HTTPS_PORT": str(port + EDGE_HTTPS_OFFSET)}


def port_settings(s: dict[str, str]) -> dict[str, str]:
    """What to change so that no two services share a port: the auth proxy moves when another service holds
    one of its ports (an install from before the public name's HTTPS port was left to Docker had 8443 on
    both). It stays on 80/443 in domain mode: there a clash is refused (port_clashes), never moved."""
    if (s.get("EDGE_HTTP_PORT") or "8080") == "80" or not port_clashes(s):
        return {}
    moved = edge_ports(s)
    return moved if not port_clashes({**s, **moved}) else {}


def csv(value: str) -> list[str]:
    return [x.strip() for x in value.split(",") if x.strip()]


AI_PROVIDERS = ("anthropic-key", "openai-key", "claude-subscription", "chatgpt-subscription")
# Contract §1 MEMORY_IMPORT_CAP: dollars a day or a month for an API key, a share of the week for Claude's
# subscription (scripts/memory_import.py reads it; the subscription's goes to SUBSCRIPTION_FEEDER_SHARE_7D).
IMPORT_CAP_USD_RE = re.compile(r"[1-9]\d{0,5}/(day|month)")
IMPORT_CAP_SHARE_RE = re.compile(r"[1-9]\d?%")


def import_cap_errors(cap: str, provider: str) -> list[str]:
    if not cap:
        return []
    if IMPORT_CAP_USD_RE.fullmatch(cap):
        if provider in ("claude-subscription", "chatgpt-subscription"):
            return ["MEMORY_IMPORT_CAP in dollars is for an API key; on a subscription give a share such as 20%"]
        return []
    if IMPORT_CAP_SHARE_RE.fullmatch(cap):
        if provider != "claude-subscription":
            return ["MEMORY_IMPORT_CAP as a share of the week is for a Claude subscription; with an API key give "
                    "dollars such as 5/day or 40/month"]
        return []
    return ["MEMORY_IMPORT_CAP must be whole dollars a day or a month (5/day, 40/month) or, on a Claude "
            "subscription, a share of the week (20%)"]


def import_cap_settings(cap: str) -> dict[str, str]:
    """What MEMORY_IMPORT_CAP sets besides itself: a subscription's share for its cap."""
    if IMPORT_CAP_SHARE_RE.fullmatch(cap or ""):
        return {"SUBSCRIPTION_FEEDER_SHARE_7D": f"{int(cap[:-1]) / 100:.2f}"}
    return {}



def offered_providers() -> tuple[str, ...]:
    """The providers this version can set up (R17: ChatGPT's sign-in cannot be stored yet)."""
    return tuple(p for p in AI_PROVIDERS
                 if p != "chatgpt-subscription" or subscription_signin.CHATGPT_STORE_SUPPORTED)
# The assistant's model before setup has asked the provider which ones the key can use (setup_boot.py
# replaces it with ai_models.choose()'s): the first of config/models.json's order. Exact ids: OpenClaw
# rewrites some ids to others (openai/gpt-5.6 to openai/gpt-5.6-sol) that a key may not be allowed.
MODEL_PREFERENCES = ai_models.load_preferences()
OPENAI_BOT_MODEL = "openai/" + MODEL_PREFERENCES["openai"]["chat"][0]
CHATGPT_BOT_MODEL = "openai-codex/gpt-5.6"
CLAUDE_BOT_MODEL = "anthropic/" + MODEL_PREFERENCES["anthropic"]["chat"][0]
GRAPH_COPY = ("The graph's search runs on this machine; reading facts out of your notes needs an API key, "
              "which a Claude or ChatGPT subscription does not give.")


def no_key_note(key: str) -> str:
    return (f"no {key}: the assistant, the vault and notes work; the knowledge graph needs it to read facts "
            f"out of your notes, and stays off until you add it: ./install secret {key}")


NO_OPENAI_NOTE = no_key_note("OPENAI_API_KEY")
SUBSCRIPTION_GRAPH_NOTE = ("the memory import reads your chats and mail into the graph on your Claude subscription, "
                           "but GRAPH_MCP_LLM_PROVIDER has the assistant's own saves to memory extract with {key}, "
                           "which is not set: they wait for it. ./install secret {key}, or let them run on the "
                           "subscription too: GRAPH_MCP_LLM_PROVIDER=claude-subscription in config/instance.env")
# The graph embeds only with the stack's own embedder (embedder/: voyage-4-nano, 1024 dimensions, on the
# CPU). These settings chose another embedder once; a value left in config/instance.env is refused.
EMBEDDING_SETTINGS = ("EMBEDDING_PROVIDER", "EMBEDDING_MODEL", "EMBEDDING_DIMENSIONS", "EMBEDDING_BASE_URL")


# What an install of the local-embedder days may still carry: values that name the embedder there is
# anyway are harmless (its vectors are already voyage-4-nano's); anything else would mean another model.
SAME_EMBEDDER = {"EMBEDDING_PROVIDER": ("local",), "EMBEDDING_MODEL": ("voyage-4-nano", "MongoDB/voyage-4-nano",
                 "voyageai/voyage-4-nano"), "EMBEDDING_DIMENSIONS": ("1024",),
                 "EMBEDDING_BASE_URL": ("http://embedder:8000/v1",)}


def embedding_errors(s: dict[str, str]) -> list[str]:
    left = [k for k in EMBEDDING_SETTINGS if s.get(k, "") and s[k] not in SAME_EMBEDDER.get(k, ())]
    if not left:
        return []
    return [f"{', '.join(left)}: the graph embeds only with voyage-4-nano on this machine. Delete "
            f"{'this setting' if len(left) == 1 else 'these settings'} from config/instance.env. A graph whose "
            "vectors were made by another model must be re-embedded first with scripts/graph_reembed.py "
            "(export-old, embed, swap, fill: see its docstring)"]


# The graph's extraction LLM: graphiti-mcp (GRAPH_MCP_LLM_PROVIDER, graphiti/config.yaml) and the importers
# (GRAPH_LLM_*). Both can extract on a Claude subscription (SUBSCRIPTION_IMPORT, SUBSCRIPTION_SERVER): the importers
# through graphiti-feeder/subscription_llm.py, graphiti-mcp (what the assistant saves while you chat) through the same
# module (graphiti/memgraph/graphiti_memgraph/subscription.py), all under the one share of the week
# (graphiti-feeder/subscription_cap.py). Neither needs an API key then.
GRAPH_ANTHROPIC_MODEL = "claude-haiku-5-5"          # the cheap Claude model, in the pinned OpenClaw catalogue
GRAPH_OPENAI_MODEL = "gpt-4o-mini"
GRAPH_SECRETS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")
EXTRACTION_KEY = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "claude-subscription": ""}
EXTRACTION_SETTINGS = {
    "openai": {"GRAPH_LLM_PROVIDER": "openai", "GRAPH_LLM_MODEL": GRAPH_OPENAI_MODEL,
               "GRAPH_LLM_BASE_URL": "https://api.openai.com/v1",
               "GRAPH_MCP_LLM_PROVIDER": "openai", "GRAPH_MCP_LLM_MODEL": GRAPH_OPENAI_MODEL},
    "anthropic": {"GRAPH_LLM_PROVIDER": "anthropic", "GRAPH_LLM_MODEL": GRAPH_ANTHROPIC_MODEL,
                  "GRAPH_LLM_BASE_URL": "https://api.anthropic.com",
                  "GRAPH_MCP_LLM_PROVIDER": "anthropic", "GRAPH_MCP_LLM_MODEL": GRAPH_ANTHROPIC_MODEL},
}


# The importers' extraction on a Claude subscription (graphiti-feeder/subscription_llm.py).
SUBSCRIPTION_IMPORT = {"GRAPH_LLM_PROVIDER": "claude-subscription", "GRAPH_LLM_MODEL": GRAPH_ANTHROPIC_MODEL,
                       "GRAPH_LLM_BASE_URL": "https://api.anthropic.com"}
# graphiti-mcp's extraction on a Claude subscription (graphiti/memgraph/graphiti_memgraph/subscription.py).
SUBSCRIPTION_SERVER = {"GRAPH_MCP_LLM_PROVIDER": "claude-subscription", "GRAPH_MCP_LLM_MODEL": GRAPH_ANTHROPIC_MODEL}


def imports_on_subscription(settings: dict[str, str]) -> bool:
    return settings.get("GRAPH_LLM_PROVIDER", "") == "claude-subscription"


def extraction_provider(settings: dict[str, str]) -> str:
    """Who extracts for graphiti-mcp: anthropic or claude-subscription when the settings say so, else OpenAI (the
    server's default)."""
    p = settings.get("GRAPH_MCP_LLM_PROVIDER", "")
    return p if p in ("anthropic", "claude-subscription") else "openai"


def graph_keys(settings: dict[str, str]) -> list[str]:
    """The secret the graph needs: its extraction LLM's (OpenAI's unless GRAPH_MCP_LLM_PROVIDER says otherwise),
    none on a Claude subscription. The embedder runs on this machine and needs none."""
    key = EXTRACTION_KEY[extraction_provider(settings)]
    return [key] if key else []


def graph_notes(secrets_set: set[str], settings: dict[str, str], copy: bool) -> list[str]:
    """Why the graph is off for want of its extraction key, if it is."""
    missing = [k for k in graph_keys(settings) if k not in secrets_set]
    if imports_on_subscription(settings):
        return [SUBSCRIPTION_GRAPH_NOTE.format(key=k) for k in missing]
    return [f"{no_key_note(k)}. {GRAPH_COPY}" if copy else no_key_note(k) for k in missing]


def graph_defaults(provider: str, secrets_set: set[str], given: dict[str, str]) -> dict[str, str]:
    """What a NEW install's extraction LLM is, from the AI provider and the keys it has.
    Settings the answers already carry are left alone (they win); the result is only the rest.
    Extraction follows the AI provider: Anthropic key -> Claude, OpenAI key -> OpenAI; a subscription
    provider uses an API key of the same family if one was given, and a ChatGPT subscription only OpenAI's."""
    has_openai, has_claude = "OPENAI_API_KEY" in secrets_set, "ANTHROPIC_API_KEY" in secrets_set
    if provider == "claude-subscription" and not has_claude:
        # The memory import runs on the subscription, under its share of the week (MEMORY_IMPORT_CAP,
        # graphiti-feeder/subscription_cap.py), and so does graphiti-mcp (what the assistant saves while chatting),
        # unless the owner gave the optional OpenAI key: then those saves use it, never wait for the weekly cap
        # and take nothing from the week.
        out = {**EXTRACTION_SETTINGS["openai"], **SUBSCRIPTION_IMPORT,
               **({} if has_openai else SUBSCRIPTION_SERVER)}
        return {k: v for k, v in out.items() if k not in given}
    if provider == "openai-key" or provider == "chatgpt-subscription":
        who = "openai" if has_openai else ""
    elif provider == "anthropic-key" or provider == "claude-subscription":
        who = "anthropic" if has_claude else ("openai" if has_openai else "")
    else:
        who = "openai" if has_openai else ("anthropic" if has_claude else "")
    return {k: v for k, v in EXTRACTION_SETTINGS[who or "openai"].items() if k not in given}


def graph_server_upgrade(secrets_set: set[str], settings: dict[str, str]) -> dict[str, str]:
    """For an install from before graphiti-mcp could extract on the subscription: its import runs on the Claude
    subscription while the server waits for an API key it was never given. Then the server moves to the
    subscription too; anything else is left as it is."""
    if not imports_on_subscription(settings) or extraction_provider(settings) == "claude-subscription":
        return {}
    if all(k in secrets_set for k in graph_keys(settings)):
        return {}
    return dict(SUBSCRIPTION_SERVER)


def graph_state(secrets_set: set[str], settings: dict[str, str] | None = None, ram_mb: int | None = None) -> str:
    """Contract §1's GRAPH_STATE. 'off-small-machine' when ram_mb is given and below what the graph's
    embedder needs (this wins); else 'on' when the extraction LLM's key is set (graph_keys), else
    'off-no-openai-key' (the published name, whichever extraction key is missing)."""
    if ram_mb is not None and ram_mb < LOCAL_EMBEDDER_MIN_RAM_MB:
        return "off-small-machine"
    if imports_on_subscription(settings or {}):
        return "on"                      # the import extracts on the Claude subscription; search is local
    return "on" if all(k in secrets_set for k in graph_keys(settings or {})) else "off-no-openai-key"


def llm_plan(secrets_set: set[str], settings: dict[str, str]) -> dict:
    """What the keys present are enough for. {'errors': [...], 'notes': [...], 'settings': {...}}"""
    out = {"errors": [], "notes": [], "settings": {}}
    model = settings.get("BOT_MODEL", "")
    custom = bool(settings.get("BOT_LLM_BASE_URL"))
    if custom:
        if not model or "/" not in model:
            out["errors"].append("BOT_LLM_BASE_URL needs BOT_MODEL=<provider>/<model id>")
    elif "ANTHROPIC_API_KEY" in secrets_set:
        if not model.startswith("anthropic/"):
            out["settings"]["BOT_MODEL"] = CLAUDE_BOT_MODEL
    elif "OPENAI_API_KEY" in secrets_set:
        if not model.startswith("openai/"):
            out["errors"].append("with only an OpenAI key, name the assistant's model: BOT_MODEL=openai/<model id>")
    else:
        out["errors"].append("the assistant needs one model key: ANTHROPIC_API_KEY, or OPENAI_API_KEY with "
                             "BOT_MODEL=openai/<model id>, or BOT_LLM_BASE_URL + BOT_LLM_API_KEY for an "
                             "OpenAI-compatible endpoint of your own")
    out["notes"] += graph_notes(secrets_set, settings, copy=False)
    return out


def ai_plan(provider: str, secrets_set: set[str], settings: dict[str, str]) -> dict:
    """llm_plan for a named AI provider. Empty provider: exactly llm_plan."""
    if not provider:
        return llm_plan(secrets_set, settings)
    out = {"errors": [], "notes": [], "settings": {}}
    table = {"anthropic-key": ("ANTHROPIC_API_KEY", CLAUDE_BOT_MODEL),
             "openai-key": ("OPENAI_API_KEY", OPENAI_BOT_MODEL),
             "claude-subscription": ("", CLAUDE_BOT_MODEL),
             "chatgpt-subscription": ("", CHATGPT_BOT_MODEL)}
    if provider not in table:
        out["errors"].append(f"AI_PROVIDER must be one of: {', '.join(AI_PROVIDERS)}")
        return out
    key, model = table[provider]
    if key and key not in secrets_set:
        out["errors"].append(f"AI_PROVIDER={provider} needs {key}")
    if not settings.get("BOT_MODEL", "").startswith(model.split("/")[0] + "/"):
        out["settings"]["BOT_MODEL"] = model
    out["notes"] += graph_notes(secrets_set, settings, copy=True)
    return out


def provider_key(settings: dict[str, str]) -> str:
    """The one key the assistant's AI needs on this installation, '' for a subscription: AI_PROVIDER's, else (an
    installation from before it) what BOT_LLM_BASE_URL or BOT_MODEL say, else Claude's, the default model."""
    provider = settings.get("AI_PROVIDER", "")
    if provider:
        return {"anthropic-key": "ANTHROPIC_API_KEY", "openai-key": "OPENAI_API_KEY"}.get(provider, "")
    if settings.get("BOT_LLM_BASE_URL"):
        return "BOT_LLM_API_KEY"
    model = settings.get("BOT_MODEL", "")
    if model.startswith("openai-codex/"):
        return ""
    return "OPENAI_API_KEY" if model.startswith("openai/") else "ANTHROPIC_API_KEY"


# Made by the installer (or the connector) when missing: never something to type.
GENERATED_SECRETS = ("UPLOAD_TOKEN",)


def required_secrets(settings: dict[str, str]) -> dict[str, str]:
    """{KEY: why} for the keys this installation cannot do without: the AI provider's own key, and what a
    module that is switched on needs (MODULES[...]["secrets"]). The graph's extraction keys are alternatives
    (graph_notes says which helps), so a module never makes them required; neither is anything else (the
    Telegram bot, Google, WhatsApp…) until its module is on."""
    out: dict[str, str] = {}
    key = provider_key(settings)
    if key:
        out[key] = "the assistant's AI"
    alternatives = {"OPENAI_API_KEY", "DEEPSEEK_API_KEY"}
    for module in csv(settings.get("MODULES", "")):
        for key in MODULES.get(module, {}).get("secrets", []):
            if key not in out and key not in GENERATED_SECRETS and key not in alternatives:
                out[key] = f"module {module}"
    return out


# ============================================================================ modules

MODULES: dict[str, dict] = {
    "auth": {
        "what": "web panel: assistant control UI, secrets form, people panel",
        "secrets": [], "requires": [],
        "next": "Local mode: open http://127.0.0.1:{EDGE_HTTP_PORT}{CONTROL_UI_PATH}/ (from another machine: "
                "ssh -L {EDGE_HTTP_PORT}:127.0.0.1:{EDGE_HTTP_PORT} <host>). The first login is in "
                "{STATE}/auth/initial-password.txt — store it, then delete the file. "
                "For a domain and a second factor: ./install auth domain",
    },
    "sync": {
        "what": "Obsidian LiveSync: the vault on your phone and laptop",
        "secrets": [], "requires": ["auth"],
        "next": "Install the Self-hosted LiveSync plugin in Obsidian and connect it: ./install module login sync "
                "prints the address and where the credentials are (docs/modules/sync.md)",
    },
    "media": {
        "what": "encrypted store for attachments, served through signed links",
        "secrets": [], "requires": ["auth"],
        "next": "Copy {DATA_DIR}/media/config/KEY-BACKUP.txt off this machine now, then check the store "
                "end to end: ./install doctor media (docs/modules/media.md)",
    },
    "telegram": {
        "what": "daily backup of your Telegram history into the vault and the graph",
        "secrets": ["TG_API_ID", "TG_API_HASH", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"], "requires": ["media"],
        "next": "TG_API_ID and TG_API_HASH are your own Telegram application's (my.telegram.org > API "
                "development tools). Sign the backup tool in to your account once: ./install module login telegram "
                "(docs/modules/telegram.md). To try with an export instead: docs/VAULT_FORMAT.md",
    },
    "whatsapp": {
        "what": "daily import of your WhatsApp backup from Google Drive",
        "secrets": ["WHATSAPP_DECRYPTION_KEY"], "requires": ["media"],
        "next": "In WhatsApp switch the chat backup to a 64-character key and back up once. Then: "
                "./install secret WHATSAPP_DECRYPTION_KEY (the key), ./install module login whatsapp (the Google "
                "account of the backup), ./install doctor whatsapp (docs/modules/whatsapp.md)",
    },
    "gmail": {
        "what": "mail into the vault and the graph; drafts from the assistant",
        "secrets": ["GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"],
        "requires": [],
        "next": "Create the Google OAuth client and link each account: ./install module login gmail "
                "(docs/modules/google.md)",
    },
    "calendar": {
        "what": "calendar and contacts export; events from the assistant",
        "secrets": ["GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"], "requires": [],
        "next": "Create the Google OAuth client and link each account: ./install module login calendar "
                "(docs/modules/google.md)",
    },
    "meetings": {
        "what": "recorder uploads, transcription and meeting notes (Suslik's meetings server, built from "
                "suslik/meetings/server)",
        "secrets": ["ANTHROPIC_API_KEY", "ELEVENLABS_API_KEY", "UPLOAD_TOKEN"], "requires": ["auth"],
        "next": "Point the recorder app at the meetings address with UPLOAD_TOKEN: docs/modules/meetings.md",
    },
    "people": {
        "what": "people registry digests and People notes in the vault",
        "secrets": [], "requires": [],
        "next": "Nothing to sign in to. It starts proposing people once chats or mail are imported "
                "(docs/modules/people.md)",
    },
    "proactive": {
        "what": "morning brief, promise tracking and nudges on Telegram or in the Suslik app",
        "secrets": ["ANTHROPIC_API_KEY"], "requires": [],
        "next": "Nothing to sign in to. Quiet hours and the brief time follow OWNER_TZ (docs/modules/proactive.md)",
    },
    "garmin": {
        "what": "your Garmin Connect health data (sleep, HRV, workouts) for the assistant's garmin skill",
        "secrets": [], "requires": [],
        "next": "Sign in from the Suslik app: Settings ▸ Connections ▸ Add a Connector ▸ Garmin "
                "(docs/modules/garmin.md). The login stays with the sync job; the assistant reads only the data",
    },
    "tailnet": {
        "what": "route the assistant's browser through a Tailscale exit node",
        "secrets": [], "requires": [],
        "next": "Join the tailnet: ./install module login tailnet, then set EXIT_NODE_HOST (docs/modules/tailnet.md)",
    },
    "backup": {
        "what": "nightly encrypted backup (restic over any rclone remote) with a restore test",
        "secrets": [], "requires": [],
        "next": "Copy the repository password {DATA_DIR}/backups/config/restic-password into a password "
                "manager now: without it the backup cannot be read. For storage off this machine: "
                "./install module login backup (creates the rclone remote), set BACKUP_REMOTE=<remote>:<bucket>, "
                "./install module add backup again (docs/modules/backup.md)",
    },
    "selfadmin": {
        "what": "the assistant can inspect and, with your approval each time, change its own installation",
        "secrets": [], "requires": ["auth"],
        "next": "It stays off until you finish: scripts/selfadmin enroll (adds an approval code to your "
                "authenticator app), then scripts/selfadmin on. Read docs/SELF_ADMIN.md first",
    },
    "suslik": {
        "what": "the Suslik server: the apps' gateway (chats, inbox, pairing); public over HTTPS when "
                "SUSLIK_PUBLIC_NAME is set",
        "secrets": [], "requires": [],
        "next": "Pair an app: ./install module login suslik prints the pairing links (docs/modules/suslik.md)",
    },
    "logins": {
        "what": "sign-ins with your password manager's saved logins (Proton Pass), "
                "filled by the host; Pay / Book only after your code each time",
        "secrets": [], "requires": ["selfadmin"],
        "next": "Set up the password manager you chose: scripts/logins providers {LOGINS_PROVIDER} lists the steps "
                "(install-cli, ./install module login logins, scripts/logins check); ./install doctor logins checks "
                "it. Read docs/modules/logins.md before scripts/logins enable",
    },
    "circles": {
        "what": "the front desk: people you invite ask through a page with a passkey; answers leave only after "
                "the rules you signed",
        "secrets": [], "requires": ["suslik"],
        "next": "Set ASKER_PUBLIC_NAME to the asker page's own host name and point it at this machine. Questions are "
                "read on your Claude subscription when Suslik runs on it; ./install secret DESK_LLM_API_KEY sets a key "
                "that answers whenever the subscription refuses (its limit), or alone otherwise. Turn circles on in "
                "the app (Settings ▸ Circles) when CIRCLES_ENROL is app; ./install module status circles then shows "
                "the set-up number the app shows. Read docs/modules/circles.md before inviting anyone",
    },
    "federation": {
        "what": "Suslik to Suslik: connected Susliks ask yours and get the answers you approve, end to end "
                "encrypted (MLS); your root key stays in fed-signer, which has no network",
        "secrets": [], "requires": ["circles"],
        "next": "Pair from the app: Connected Susliks, then the other owner scans your code or you both compare the "
                "safety number. FEDERATION_PUBLIC_NAME gives it a host name of its own; empty, peers reach "
                "/federation/v1/ on SUSLIK_PUBLIC_NAME. Read docs/modules/federation.md first",
    },
}


# Modules whose build uses third-party code that nobody has licensed (docs/LICENSING.md). The
# notice is shown whenever such a module is switched on; interactively it must be accepted.
LICENCE_NOTICES: dict[str, str] = {
    "sync": "sync requires upstream licence; build-from-source at your own discretion. Its bridge is built on "
            "this machine from livesync-bridge (github.com/vrtmrz/livesync-bridge), whose author has published "
            "no licence for it, plus this project's patch, which quotes upstream lines. Only that author can "
            "grant a licence to their code; until they do, building and running it is your own decision "
            "(docs/modules/sync.md).",
}


def licence_notices(modules: list[str]) -> list[str]:
    return [f"  NOTE: {LICENCE_NOTICES[m]}" for m in modules if m in LICENCE_NOTICES]


# Images of containers a module's job starts when it runs; `up` never starts them.
ON_DEMAND = {"telegram": ["telegram-backup"], "backup": ["backup"], "whatsapp": ["whatsapp-importer"]}

# What the from-scratch install test (scripts/e2e-install-test.sh) shows about each module.
#   proven        its jobs ran in a clean installation on synthetic data and did their work
#   experimental  part of it cannot be shown without a real account, key or export: `limits`
#                 says which part and what you must do yourself
#   unavailable   cannot be installed yet
STATES: dict[str, tuple[str, str]] = {
    "auth": ("proven", ""),
    "sync": ("proven", "server side; a real Obsidian client is not part of the test"),
    "media": ("proven", "store and signed links; an object-storage remote is not part of the test"),
    "people": ("proven", ""),
    "proactive": ("proven", "with a stand-in for the model; the meeting digest needs module meetings"),
    "backup": ("proven", "to a directory through rclone; a remote of your own is rclone's part and is not "
                         "exercised: run the job once and read ./install doctor backup"),
    "telegram": ("experimental", "the sign-in and the export from Telegram need a real account and were never "
                                 "run by the test; rendering, encrypted media and the vault are proven from a "
                                 "synthetic export. After ./install module login telegram run the job once by hand"),
    "whatsapp": ("experimental", "the download from Google Drive needs a real backup and a Google sign-in and was "
                                 "never run by the test; decrypting with the 64-character key, daily increments, "
                                 "encrypted media and the vault are proven from a synthetic backup"),
    "gmail": ("experimental", "the service is proven; linking a real Google account is not part of the test"),
    "calendar": ("experimental", "the service is proven; linking a real Google account is not part of the test"),
    "tailnet": ("experimental", "never run by the test: it needs a tailnet"),
    "garmin": ("experimental", "never run by the test: it needs a Garmin account. The sign-in and the job are tested "
                               "with a stand-in for Garmin"),
    "selfadmin": ("experimental", "exercised on the first host only; off until you enrol and switch it on"),
    "meetings": ("experimental", "never run by the test: transcription needs real ElevenLabs and Anthropic keys and "
                                 "a recorder; the server's own tests run in CI (the suslik workflow). Upload one "
                                 "recording and read ./install doctor meetings. A release does not ship its image yet: "
                                 "the apps offer it only where it was built, so add it here"),
    "suslik": ("experimental", "pairing and the gateway are tested; Google push is off on self-built servers "
                               "(no Firebase key)"),
    "logins": ("experimental", "never run by the test: proven on the first host only, with fake password managers "
                               "and a test site. Filling logins needs the older layout for now: here the module "
                               "sets the password manager up and checks it, and scripts/logins enable refuses"),
    "circles": ("experimental", "never run by the test with a real asker: passkeys, the gate and the release are "
                                "tested with a virtual authenticator and stand-ins; it refuses the legacy layout, "
                                "Google actions and a Docker older than the DNS fix"),
    "federation": ("experimental", "never run by the test between two real hosts: two Susliks end to end, MLS's "
                                   "RFC 9420 vectors and the adversarial cases run in CI (the federation workflow); "
                                   "pair one test Suslik before anyone real"),
}


def with_requirements(modules: list[str]) -> list[str]:
    """`modules` plus everything they need, each once, requirements first."""
    out: list[str] = []

    def add(name: str) -> None:
        if name not in MODULES:
            raise Stop(f"unknown module {name!r}; ./install module list")
        for req in MODULES[name]["requires"]:
            add(req)
        if name not in out:
            out.append(name)
    for name in modules:
        add(name)
    return out


def dependents(name: str, enabled: list[str]) -> list[str]:
    return [m for m in enabled if name in MODULES[m]["requires"]]


def missing_secrets(modules: list[str], have: set[str]) -> dict[str, list[str]]:
    out = {}
    for name in modules:
        miss = [k for k in MODULES[name]["secrets"] if k not in have]
        if miss:
            out[name] = miss
    return out


# ============================================================================ I/O helpers

def say(text: str = "") -> None:
    print(text, flush=True)


def read_file(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def write_file(path: str, text: str, mode: int = 0o644) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    if os.getuid() == 0:
        # Run by root on a machine whose files belong to the containers' user: a root-owned
        # mode-600 file would be unreadable to the scheduler. Follow the directory's owner.
        owner = os.stat(os.path.dirname(path))
        os.chown(path, owner.st_uid, owner.st_gid)


def settings_now() -> dict[str, str]:
    return parse_env(read_file(INSTANCE_ENV))


def secret_names() -> set[str]:
    """Names of the secrets that have a value. Values are never returned."""
    return {k for k, v in parse_env(read_file(SECRETS_ENV)).items() if v}


def set_secrets(values: dict[str, str]) -> None:
    for key, value in values.items():
        if "\n" in value or "\r" in value:
            raise Stop(f"{key}: a secret cannot contain a line break")
    text = read_file(SECRETS_ENV) or read_file(SECRETS_TEMPLATE)
    write_file(SECRETS_ENV, merge_env(text, values, quote=lambda v: v), 0o600)


MEETINGS_URL_IN_STACK = "http://meeting-sync:8000"


def set_settings(values: dict[str, str]) -> None:
    if "MODULES" in values:        # the Suslik server reaches meetings only when that module runs
        values = {**values, "SUSLIK_MEETINGS_URL": MEETINGS_URL_IN_STACK if "meetings" in csv(values["MODULES"]) else ""}
    text = merge_env(read_file(INSTANCE_ENV) or read_file(EXAMPLE_ENV), values)
    # Every write keeps the published ports apart (port_settings), so an install whose ports met is mended the
    # next time anything is switched, by the installer or by the connector alike.
    moved = port_settings({**parse_env(read_file(EXAMPLE_ENV)), **parse_env(text)})
    write_file(INSTANCE_ENV, merge_env(text, moved) if moved else text)


def refuse_legacy() -> None:
    if os.path.exists(INSTANCE_ENV) and settings_now().get("STACK_LAYOUT", "legacy") != "hardened":
        raise Stop("config/instance.env says this checkout runs the older layout (STACK_LAYOUT is not "
                   "'hardened'). The installer does not touch such a host.")


def run(cmd: list[str], check: bool = True, quiet: bool = False, timeout: int | None = None,
        env: dict | None = None) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, cwd=ROOT, text=True, timeout=timeout, env=env,
                       stdout=subprocess.PIPE if quiet else None,
                       stderr=subprocess.STDOUT if quiet else None)
    if check and r.returncode != 0:
        tail = "\n".join((r.stdout or "").splitlines()[-15:]) if quiet else ""
        raise Stop(f"`{' '.join(cmd[:4])} ...` failed (exit {r.returncode})" + (f":\n{tail}" if tail else ""))
    return r


def stack(*args: str, **kw) -> subprocess.CompletedProcess:
    return run([os.path.join(ROOT, "scripts", "stack"), *args], **kw)


def out_of(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


class Asker:
    """Questions, or their answers from a file."""

    def __init__(self, answers: dict[str, str] | None):
        self.answers, self.interactive = answers or {}, answers is None

    def ask(self, key: str, question: str, default: str = "", secret: bool = False,
            check=None, help_text: str = "") -> str:
        if not self.interactive:
            value = self.answers.get(key, default)
            problem = check(value) if check and value else None
            if problem:
                raise Stop(f"{key}: {problem}")
            return value
        if help_text:
            say(help_text)
        while True:
            shown = "(kept)" if secret and default else default
            prompt = f"{question}{f' [{shown}]' if shown else ''}: "
            value = (getpass.getpass(prompt) if secret else input(prompt)).strip() or default
            problem = check(value) if check and value else None
            if not problem:
                return value
            say(f"  {problem}")

    def yes(self, key: str, question: str, default: bool = True) -> bool:
        if not self.interactive:
            return self.answers.get(key, "yes" if default else "no").lower() in ("1", "y", "yes", "on", "true")
        answer = input(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
        return default if not answer else answer.startswith("y")


# ============================================================================ checks

def machine_facts() -> dict:
    facts = {"uid": os.getuid(), "gid": os.getgid(), "ram_mb": 0, "disk_gb": 0.0}
    for line in read_file("/proc/meminfo").splitlines():
        if line.startswith("MemTotal:"):
            facts["ram_mb"] = int(line.split()[1]) // 1024
    facts["disk_gb"] = shutil.disk_usage(ROOT).free / 1e9
    facts["installed"] = os.path.exists(INSTANCE_ENV) and os.path.exists(SECRETS_ENV)
    facts["docker"] = parse_version(out_of(["docker", "version", "--format", "{{.Server.Version}}"]))
    compose = out_of(["docker", "compose", "version", "--short"]) or out_of(["docker-compose", "version", "--short"])
    facts["compose"] = parse_version(compose)
    facts["docker_gid"] = str(os.stat("/var/run/docker.sock").st_gid) if os.path.exists("/var/run/docker.sock") else ""
    facts["subnets"] = []
    for net in out_of(["docker", "network", "ls", "-q"]).split():
        facts["subnets"] += out_of(["docker", "network", "inspect", net, "--format",
                                    "{{range .IPAM.Config}}{{.Subnet}} {{end}}"]).split()
    return facts


def check_machine(facts: dict) -> tuple[list[str], list[str], dict]:
    """(errors, warnings, sizing settings)"""
    errors, warnings = [], []
    if sys.version_info < (3, 9):
        errors.append("Python 3.9 or newer is needed")
    if not facts["docker"]:
        errors.append("Docker is not installed, not running, or this user may not use it "
                      "(https://docs.docker.com/engine/install/ ; then add yourself to the docker group)")
    elif facts["docker"][:2] < MIN_DOCKER:
        errors.append(f"Docker {'.'.join(map(str, facts['docker']))} is too old; {MIN_DOCKER[0]}+ is needed")
    if not facts["compose"]:
        errors.append("Docker Compose v2 is missing (the docker-compose-plugin package)")
    elif facts["compose"][:2] < MIN_COMPOSE:
        errors.append(f"Docker Compose {'.'.join(map(str, facts['compose']))} is too old; 2.20+ is needed")
    if facts["uid"] not in (0, CONTAINER_UID):
        errors.append(f"your user id is {facts['uid']}; the assistant's container works as user {CONTAINER_UID} "
                      f"and must own its files. Install as the user with id {CONTAINER_UID} (the first user "
                      "on most systems) or as root")
    for tool in ("bash", "git"):
        if not shutil.which(tool):
            errors.append(f"{tool} is not installed")
    size = sizing(facts["ram_mb"], facts["disk_gb"], bool(facts.get("installed")))
    return errors + size["errors"], warnings + size["warnings"], size["settings"]


def port_free(port: int) -> bool:
    import socket
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


# ============================================================================ Telegram id

def telegram_call(token: str, method: str, api_root: str = "", **params) -> dict:
    url = f"{(api_root or 'https://api.telegram.org').rstrip('/')}/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode() if params else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=40) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code in (401, 404):
            raise Stop("Telegram does not accept this bot token (create one with @BotFather, /newbot)")
        raise Stop(f"Telegram answered HTTP {e.code}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Stop(f"cannot reach Telegram ({e.__class__.__name__})")       # never the URL: it holds the token


def discover_telegram_id(token: str, api_root: str = "", wait: int = 180, announce=say) -> str:
    """Wait for someone to message the bot and return their id."""
    me = telegram_call(token, "getMe", api_root).get("result", {})
    announce(f"Open Telegram, find @{me.get('username', 'your bot')} and send it any message "
             f"(waiting up to {wait // 60} min)...")
    deadline, offset = time.time() + wait, 0
    while time.time() < deadline:
        updates = telegram_call(token, "getUpdates", api_root, timeout=25, offset=offset).get("result", [])
        for update in updates:
            offset = max(offset, update.get("update_id", 0) + 1)
            sender = (update.get("message") or {}).get("from") or {}
            if sender.get("id") and not sender.get("is_bot"):
                announce(f"Message from {sender.get('first_name', '?')} — id {sender['id']}")
                return str(sender["id"])
    raise Stop("no message arrived. If the assistant is already running it takes the messages itself: "
               "stop it first (scripts/stack stop openclaw-gateway)")


# ============================================================================ the install

def gather(asker: Asker, facts: dict, size_settings: dict) -> tuple[dict, dict, list]:
    """(settings to write, secrets to write, notes to show) for a first or repeated run."""
    current, first_run = settings_now(), not os.path.exists(INSTANCE_ENV)
    options, given_settings, given_secrets = split_answers(asker.answers)
    settings: dict[str, str] = {}
    if first_run:
        default_root = os.path.join(os.path.dirname(ROOT), os.path.basename(ROOT) + "-data")
        data_root = asker.ask("DATA_ROOT", "Directory for the vault and all data", default_root,
                              check=lambda v: None if os.path.isabs(v) else "an absolute path, please")
        gid = facts["gid"] if facts["uid"] == CONTAINER_UID else CONTAINER_UID
        settings.update(fresh_settings(ROOT, os.path.abspath(data_root), CONTAINER_UID, gid, facts["docker_gid"]))
        settings.update(size_settings)
        settings["STACK_NET"] = pick_stack_net(facts["subnets"])

    say("\n— You —")
    name = asker.ask("OWNER_NAME", "Your name as it appears on your own messages (e.g. Alex Example)",
                     current.get("OWNER_NAME", ""))
    if not name:
        raise Stop("OWNER_NAME is needed")
    if first_run or name != current.get("OWNER_NAME"):
        other = asker.ask("OWNER_NAME_OTHER_SCRIPT", "The same name as people write it in another alphabet, "
                          "if they do (optional, e.g. Алекс Пример)", "")
        nicks = csv(asker.ask("OWNER_EXTRA_NICKNAMES", "Nicknames people call you, in any alphabet, "
                              "comma-separated (optional)", ""))
        identity = derive_identity(name, nicks, other)
        settings.update(identity)
        if asker.interactive:
            say("  Derived name forms (edit config/instance.env later to tune them):")
            for key in ("OWNER_GRAPH_FORMS", "OWNER_NICKNAMES", "OWNER_EMAIL_NAMES", "OWNER_ALIASES",
                        "OWNER_MENTION_WORDS"):
                settings[key] = input(f"    {key} [{identity[key]}]: ").strip() or identity[key]
    tz_default = current.get("OWNER_TZ") if not first_run else (
        read_file("/etc/timezone").strip() or os.path.realpath("/etc/localtime").split("zoneinfo/")[-1])
    if not re.fullmatch(r"[A-Za-z_]+/[A-Za-z0-9_+/-]+", tz_default or ""):
        tz_default = "UTC"
    settings["OWNER_TZ"] = asker.ask("OWNER_TZ", "Your time zone (IANA name)", tz_default)

    say("\n— Telegram (optional) —")
    secrets: dict[str, str] = {}
    have = secret_names()
    token = asker.ask("TELEGRAM_BOT_TOKEN", "Telegram bot token from @BotFather (empty: no Telegram, use the Suslik apps)",
                      "kept" if "TELEGRAM_BOT_TOKEN" in have else "",
                      secret=True, help_text="  Create a bot: message @BotFather, send /newbot, copy the token it gives you.")
    if token and token != "kept":
        secrets["TELEGRAM_BOT_TOKEN"] = token
    has_token = bool(token) or "TELEGRAM_BOT_TOKEN" in have
    owner = asker.ask("TELEGRAM_OWNER_ID", "Your numeric Telegram id (empty: find it by messaging the bot)"
                      if has_token else "Your numeric Telegram id (only with a bot token; empty: none)",
                      current.get("TELEGRAM_OWNER_ID", "") if not first_run else "",
                      check=lambda v: None if re.fullmatch(r"\d{4,15}", v) else "digits only")
    if has_token and not owner:
        if not asker.interactive:
            raise Stop("TELEGRAM_OWNER_ID is needed when TELEGRAM_BOT_TOKEN is set (./install telegram-id finds it)")
        real = secrets.get("TELEGRAM_BOT_TOKEN") or parse_env(read_file(SECRETS_ENV)).get("TELEGRAM_BOT_TOKEN", "")
        owner = discover_telegram_id(real, given_settings.get("TELEGRAM_API_ROOT", current.get("TELEGRAM_API_ROOT", "")))
    if owner and not has_token:
        raise Stop("TELEGRAM_BOT_TOKEN is needed when TELEGRAM_OWNER_ID is set (from @BotFather), "
                   "or leave both empty for no Telegram")
    settings["TELEGRAM_OWNER_ID"] = owner
    if owner and (first_run or not current.get("TELEGRAM_EXPORT_SELF_ID")):
        settings["TELEGRAM_EXPORT_SELF_ID"] = owner

    say("\n— Model keys —")
    for key, question, text in (
            ("ANTHROPIC_API_KEY", "Anthropic API key (the assistant; empty to skip)",
             "  The assistant needs ONE of: an Anthropic key, an OpenAI key, or your own OpenAI-compatible endpoint.\n"
             "  The knowledge graph reads facts out of your notes with an Anthropic or OpenAI key, or with a\n"
             "  Claude subscription; its search runs on this machine (about 2 GB of memory)."),
            ("OPENAI_API_KEY", "OpenAI API key (voice notes, chat pictures, graph memory off the subscription; "
             "empty to skip)", "")):
        value = asker.ask(key, question, "kept" if key in have else "", secret=True, help_text=text)
        if value and value != "kept":
            secrets[key] = value
    secrets.update({k: v for k, v in given_secrets.items() if v and k not in secrets})
    offered = offered_providers()
    provider = asker.ask("AI_PROVIDER", "AI provider: " + ", ".join(offered) + " (empty: whatever the keys allow)",
                         current.get("AI_PROVIDER", "") or ("anthropic-key" if asker.interactive and (
                             "ANTHROPIC_API_KEY" in have or "ANTHROPIC_API_KEY" in secrets) else ""),
                         check=lambda v: None if v in offered else "one of " + ", ".join(offered))
    limit = asker.ask("AI_MONTHLY_LIMIT_USD", "Monthly AI spend limit in whole dollars (empty: no limit)",
                      current.get("AI_MONTHLY_LIMIT_USD", ""),
                      check=lambda v: None if re.fullmatch(r"[1-9]\d{0,6}", v) else "a whole number of dollars, 1 or more")
    settings["AI_PROVIDER"], settings["AI_MONTHLY_LIMIT_USD"] = provider, limit
    cap = asker.ask("MEMORY_IMPORT_CAP", "Memory import cap: dollars a day or a month for an API key (5/day, 40/month), "
                    "a share of the week for a Claude subscription (20%); empty: 5/day or 20%",
                    current.get("MEMORY_IMPORT_CAP", ""),
                    check=lambda v: "; ".join(import_cap_errors(v, provider)) or None,
                    help_text="  Once you connect Telegram, WhatsApp or mail, the server reads their whole history into\n"
                              "  your memory with this AI. That costs tokens; the import stops at this cap and goes on\n"
                              "  in the next day, month or week.")
    settings["MEMORY_IMPORT_CAP"] = cap
    settings.update(import_cap_settings(cap))

    say("\n— Modules —")
    wanted = csv(asker.answers["MODULES"]) if "MODULES" in asker.answers else None
    if wanted is None:
        wanted = csv(current.get("MODULES", "")) if not first_run else (
            ["auth"] if asker.yes("AUTH", "Start the web panel (reachable only from this machine)?") else [])
        if asker.interactive and first_run:
            say("  Everything else is added later, one at a time: ./install module list")
    given_settings.pop("MODULES", None)
    settings.update(given_settings)                       # explicit answers win over what was derived
    settings["MODULES"] = ",".join(with_requirements(wanted))
    if first_run:                                         # an install that has settings keeps its extraction LLM
        settings.update(graph_defaults(provider, have | set(secrets), given_settings))
    else:                                                 # unless its chat saves wait for a key it never got
        settings.update({k: v for k, v in graph_server_upgrade(
            have | set(secrets), {**current, **settings}).items() if k not in given_settings})
    for line in licence_notices([m for m in csv(settings["MODULES"]) if m not in csv(current.get("MODULES", ""))]):
        say(line)

    merged = {**parse_env(read_file(EXAMPLE_ENV)), **current, **settings}
    public = public_settings(merged)
    settings.update(public)
    merged.update(public)
    if first_run and "EDGE_HTTP_PORT" not in given_settings:
        # after the public name's ports are known: the auth proxy takes none of them, nor a port in use here
        ports = edge_ports(merged, port_free)
        settings.update(ports)
        merged.update(ports)
    plan = ai_plan(merged.get("AI_PROVIDER", ""), have | set(secrets), merged)
    plan["settings"]["GRAPH_STATE"] = graph_state(have | set(secrets), merged, facts.get("ram_mb"))
    settings.update(plan["settings"])
    merged.update(plan["settings"])
    problems = validate_settings(merged) + plan["errors"]
    if problems:
        raise Stop("cannot continue:\n  - " + "\n  - ".join(problems))
    if not first_run:
        # GRAPH_STATE follows the keys: recomputed only when this run was given one, or a setting that picks the graph's
        # model, never by a run that changes something else
        graph_inputs = bool(secrets) or any(k == "AI_PROVIDER" or k.startswith(("GRAPH_", "EMBEDDING_"))
                                            for k in given_settings)
        settings = changed_only(settings, current, given_settings, graph_inputs)
    return settings, secrets, plan["notes"]


def changed_only(settings: dict[str, str], current: dict[str, str], given: dict[str, str],
                 graph_inputs: bool = False) -> dict[str, str]:
    """What a repeated run writes: the keys it was given, and what it derived that changes the value in force (the
    file's, else the example's). Never a blank for a key it was not given, and GRAPH_STATE only when given or when the
    run was given what it follows (`graph_inputs`: a key, the provider; `./install secret` recomputes it too).
    2026-12-09: an answers file holding one key appended AI_PROVIDER=, AI_MONTHLY_LIMIT_USD=, MEMORY_IMPORT_CAP=,
    SUSLIK_FALLBACK_NAME= and GRAPH_STATE=on to a running install."""
    before = {**parse_env(read_file(EXAMPLE_ENV)), **current}
    out = {}
    for key, value in settings.items():
        if key in given:
            out[key] = value
        elif (key == "GRAPH_STATE" and not graph_inputs) or value == "" or value == before.get(key, ""):
            continue
        else:
            out[key] = value
    return out


# Data directories of root containers with every capability dropped (public-edge's certificate
# store): without CAP_DAC_OVERRIDE such a root cannot read a uid-1000 0700 tree, so they stay root's.
ROOT_OWNED_DATA = ("public-edge",)
# Data directories with an ownership map of their own (the circles design §13): stack-init gives each directory its
# owner, group and mode (desk-llm's bearer is group PGID, fed-signer's key has a UID of its own), so the ownership
# pass leaves them out and puts back what it found there when it has to sweep them (DATA_DIR inside the checkout).
OWN_MAP_DATA = ("circles", "federation")


def _owners_under(paths) -> dict[str, tuple[int, int]]:
    """{path: (uid, gid)} of every entry under each existing directory in `paths`, symlinks not followed."""
    out = {}
    for top in paths:
        if not os.path.isdir(top) or os.path.islink(top):
            continue
        for d, dirs, files in os.walk(top):
            for p in [d, *(os.path.join(d, n) for n in dirs + files)]:
                st = os.lstat(p)
                out[p] = (st.st_uid, st.st_gid)
    return out


def openclaw_home(settings: dict[str, str]) -> str:
    """The assistant's home over this run's settings (config/instance_settings.py openclaw_home)."""
    return settings.get("OPENCLAW_CONFIG_DIR") or settings.get("OPENCLAW_DIR") or os.path.join(ROOT, "openclaw")


def take_ownership(settings: dict[str, str]) -> None:
    """As root: hand the checkout and the data directories to the containers' user."""
    if os.getuid() != 0:
        return
    for path in (settings["VAULT_HOST_DIR"], settings["DATA_DIR"]):
        os.makedirs(path, exist_ok=True)
    owner = f"{CONTAINER_UID}:{CONTAINER_UID}"
    data = settings["DATA_DIR"]
    mapped = _owners_under(os.path.join(data, entry) for entry in OWN_MAP_DATA)
    home = openclaw_home(settings)          # the assistant's home, when it is kept outside the checkout
    for path in (ROOT, settings["VAULT_HOST_DIR"], *([home] if os.path.isdir(home) and not (home + os.sep).startswith(ROOT + os.sep) else [])):
        subprocess.run(["chown", "-R", owner, path], check=True)
    subprocess.run(["chown", owner, data], check=True)
    for entry in sorted(os.listdir(data)):
        if entry not in ROOT_OWNED_DATA and entry not in OWN_MAP_DATA:
            subprocess.run(["chown", "-R", owner, os.path.join(data, entry)], check=True)
    for entry in ROOT_OWNED_DATA:
        # Also when DATA_DIR sits inside the checkout, or an older installer handed it over.
        path = os.path.join(data, entry)
        if os.path.isdir(path) and not os.path.islink(path):
            subprocess.run(["chown", "-R", "0:0", path], check=True)
    for path, (uid, gid) in mapped.items():   # swept with the checkout when DATA_DIR is inside it: put them back
        os.chown(path, uid, gid, follow_symlinks=False)
    subprocess.run(["git", "config", "--global", "--add", "safe.directory", ROOT], check=False)
    say(f"  running as root: the checkout and the data directories now belong to user {CONTAINER_UID}")


def service_states() -> dict[str, tuple[str, str]]:
    """service -> (state, health) of every container of the stack."""
    r = stack("ps", "-a", "--format", "json", check=False, quiet=True)
    text = (r.stdout or "").strip()
    rows = []
    try:
        rows = json.loads(text) if text.startswith("[") else [json.loads(l) for l in text.splitlines() if l.startswith("{")]
    except ValueError:
        pass
    return {row.get("Service", "?"): (row.get("State", ""), row.get("Health", "")) for row in rows}


def wait_healthy(seconds: int, announce=say) -> list[str]:
    """Wait until every service runs and every health check passes; returns what did not."""
    deadline, bad = time.time() + seconds, ["nothing started"]
    while time.time() < deadline:
        states = service_states()
        bad = [f"{name} ({state}{'/' + health if health else ''})" for name, (state, health) in sorted(states.items())
               if state != "running" or health not in ("", "healthy")]
        if states and not bad:
            return []
        time.sleep(5)
    return bad


def meetings_server_dir(settings: dict[str, str]) -> str:
    """Where the meeting-sync image is built from: suslik/meetings/server of this tree, or
    MEETINGS_SERVER_DIR (relative to this repository; stack/compose.yml has the same default)."""
    return os.path.normpath(os.path.join(ROOT, settings.get("MEETINGS_SERVER_DIR") or "suslik/meetings/server"))


def fetch_images(settings: dict[str, str], *services: str) -> None:
    """The stack's own images: built from this checkout, or pulled when IMAGE_SOURCE=pull
    (scripts/stack turns the setting into image names)."""
    if settings.get("IMAGE_SOURCE", "build") == "pull":
        lock = images_lock.read(ROOT)
        if images_lock.applies(lock, settings):
            # A release pins its images by digest (images.lock): pull those, never a tag; build what
            # cannot be pulled (scripts/images_lock.py). setup_boot.py has usually fetched them already.
            if not services:
                say(f"\nPulling the release's images from {lock.prefix} by digest...")
            def run_quiet(argv: list[str]) -> tuple[int, str]:
                r = run(argv, check=False, quiet=True, timeout=3600)
                return r.returncode, r.stdout or ""
            try:
                images_lock.fetch(lock, ROOT, os.path.join(ROOT, "scripts", "stack"), run_quiet,
                                  lambda t: say("  " + t.splitlines()[0]), services)
            except RuntimeError as e:
                raise Stop(str(e)) from None
            return
        if not services:
            say(f"\nPulling images from {settings.get('IMAGE_REGISTRY') or 'ghcr.io'}/{settings.get('IMAGE_NAMESPACE', '')} "
                "(the first time this downloads several GB)...")
        stack("pull", *services, quiet=True, timeout=3600)
        return
    if not services:
        say("\nBuilding images (the first time this downloads several GB)...")
    build_changed(settings, services)


def _image_id(image: str) -> str:
    return out_of(["docker", "image", "inspect", "-f", "{{.Id}}", image])


def build_changed(settings: dict[str, str], services: tuple[str, ...] = ()) -> list[str]:
    """Build the stack's own images whose inputs changed since this machine built them (scripts/build_inputs.py),
    and record what each was built from in STATE_DIR/image-sources.json. An unchanged image is not rebuilt, so
    it keeps its ID and `up -d` recreates nothing: a builder may give an unchanged build a new ID (a timestamp
    in its metadata, a cache it lost). Returns the services built. Without the compose config, builds them all."""
    record_path = os.path.join(settings.get("STATE_DIR") or os.path.join(ROOT, "state"), "image-sources.json")
    try:
        cfg = subprocess.run([os.path.join(ROOT, "scripts", "stack"), "config", "--format", "json"], cwd=ROOT,
                             capture_output=True, text=True, timeout=300)
        todo = build_inputs.built_services(json.loads(cfg.stdout), services) if cfg.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        todo = None
    if not todo:
        stack("build", *services, quiet=True, timeout=3600)
        return list(services)
    # A gateway image named by OPENCLAW_IMAGE is built by the OpenClaw update with its own patches, at the version the
    # state was written by (docs/UPDATES.md): this build would put the pinned OpenClaw under that name instead.
    hand_named = todo.get(openclaw_version.SERVICE, {}).get("image", "")
    kept = {openclaw_version.SERVICE} if hand_named and hand_named != "mybot/openclaw:latest" else set()
    if kept:
        todo.pop(openclaw_version.SERVICE)
        say(f"  {openclaw_version.SERVICE}: kept {hand_named} (OPENCLAW_IMAGE names it; the OpenClaw update builds it)")
        if not todo and not [s for s in services if s not in kept]:
            return []
    try:
        with open(record_path, encoding="utf-8") as f:
            record = json.load(f)
    except (OSError, ValueError):
        record = {}
    if not isinstance(record, dict):
        record = {}
    wanted, stale = {}, []
    for name, b in sorted(todo.items()):
        try:
            wanted[name] = build_inputs.source_hash(b["context"], b["dockerfile"], b["args"], b["target"])
        except OSError:
            wanted[name] = ""
        seen = record.get(b["image"]) or {}
        if not wanted[name] or seen.get("source") != wanted[name] or not seen.get("id") \
                or seen.get("id") != _image_id(b["image"]):
            stale.append(name)
    # a service asked for by name that compose does not show (its profile is off) is built as before
    missing = [s for s in services if s not in todo and s not in kept]
    if stale or missing:
        stack("build", *stale, *missing, quiet=True, timeout=3600)
    for name in stale:
        image = todo[name]["image"]
        if wanted[name] and (image_id := _image_id(image)):
            record[image] = {"source": wanted[name], "id": image_id}
    if stale:
        os.makedirs(os.path.dirname(record_path), exist_ok=True)
        tmp = record_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=1, sort_keys=True)
        os.replace(tmp, record_path)
    if not stale and not missing and not services:
        say("  every image is up to date with its source; nothing to build")
    return stale + missing


def apply(settings: dict[str, str], build: bool = True) -> None:
    """Render the generated config, build what is missing and start what MODULES asks for."""
    merged = settings_now()
    take_ownership(merged)
    env = dict(os.environ)
    proxy_config = os.path.join(merged.get("STATE_DIR") or os.path.join(ROOT, "state"), "auth", "Caddyfile")
    proxy_before = read_file(proxy_config)
    run([sys.executable, os.path.join(ROOT, "scripts", "stack-init.py")], env=env)
    take_ownership(merged)
    run([sys.executable, os.path.join(ROOT, "scripts", "render-openclaw.py"), "--update",
         os.path.join(openclaw_home(merged), "openclaw.json")],
        quiet=True)
    if build:
        fetch_images(merged)
        for module in csv(merged.get("MODULES", "")):
            for service in ON_DEMAND.get(module, ()):                        # run on demand, not part of `up`
                fetch_images(merged, service)
    say("Starting...")
    stack("up", "-d", "--remove-orphans", quiet=True, timeout=1800)
    if proxy_before and proxy_changed(proxy_before, read_file(proxy_config)):
        # The proxy reads its config once, from a file mounted into it: a module that adds a
        # route (media links, vault sync) is reachable only after the proxy is recreated.
        stack("up", "-d", "--force-recreate", "--no-deps", "edge", quiet=True, timeout=300)
        say("  the auth proxy was recreated with its new routes.")


def proxy_changed(before: str, after: str) -> bool:
    """Did the rendered proxy config change in anything but nothing at all?"""
    return before.strip() != after.strip()


def next_steps(settings: dict[str, str], notes: list[str]) -> None:
    state = settings.get("STATE_DIR") or os.path.join(ROOT, "state")
    fmt = {**settings, "STATE": state}
    say("\nWhat to do next")
    if settings.get("TELEGRAM_OWNER_ID"):
        say("  1. Send your bot a message on Telegram. It answers only the Telegram id you gave.")
    else:
        say("  1. Open the Suslik app and pair it: ./install module login suslik")
    step = 2
    for name in csv(settings.get("MODULES", "")):
        say(f"  {step}. {name}: " + MODULES[name]["next"].format_map(_Blank(fmt)))
        step += 1
    say(f"  {step}. Add what you want next, one module at a time: ./install module list")
    say(f"  {step + 1}. Check any time: ./install doctor      Logs: scripts/stack logs -f openclaw-gateway")
    for note in notes:
        say(f"\n  Note: {note}")


class _Blank(dict):
    def __missing__(self, key):
        return ""


def guided(args: list[str], first_run: bool, tty: bool) -> bool:
    """Does `./install ARGS` start the guided setup (scripts/setup_terminal.py)? On a checkout that was never
    installed, asked from a terminal, without --answers or --manual."""
    return first_run and tty and "--answers" not in args and "--manual" not in args and "--no-start" not in args


def cmd_install(args: list[str]) -> int:
    if guided(args, not os.path.exists(INSTANCE_ENV), sys.stdin.isatty()):
        if os.getuid() != 0:
            raise Stop("the guided setup gets this server an HTTPS address and installs system services: run it as "
                       "root, `sudo ./install`. (`./install --manual` asks the installer's own questions instead, "
                       "for an install reachable only from this machine.)")
        os.execv(sys.executable, [sys.executable, os.path.join(ROOT, "scripts", "setup_terminal.py"), "run"])
    answers = None
    if "--answers" in args:
        path = args[args.index("--answers") + 1]
        if not os.path.isfile(path):
            raise Stop(f"answers file not found: {path}")
        answers = parse_env(read_file(path))
    refuse_legacy()
    asker = Asker(answers)
    say("Checking this machine...")
    facts = machine_facts()
    errors, warnings, size_settings = check_machine(facts)
    for w in warnings:
        say(f"  warning: {w}")
    if errors and (answers or {}).get("SKIP_CHECKS") != "yes":
        raise Stop("this machine is not ready:\n  - " + "\n  - ".join(errors))
    say(f"  Docker {'.'.join(map(str, facts['docker']))}, Compose {'.'.join(map(str, facts['compose']))}, "
        f"{facts['ram_mb']} MB memory, {facts['disk_gb']:.0f} GB free")
    settings, secrets, notes = gather(asker, facts, size_settings)
    set_settings(settings)
    if secrets or not os.path.exists(SECRETS_ENV):
        set_secrets(secrets)
    say(f"\nWrote config/instance.env ({len(settings)} settings) and secrets.env "
        f"({len(secrets)} value(s) set; file mode 600).")
    if (answers or {}).get("START", "yes") == "no" or "--no-start" in args:
        say("Not starting (START=no). Start with: scripts/stack-init.py && scripts/stack up -d --build")
        return 0
    apply(settings)
    if (answers or {}).get("WAIT_SECONDS") == "0":
        say("Started; not waiting (WAIT_SECONDS=0).")
        return 0
    wait = int((answers or {}).get("WAIT_SECONDS", "600"))
    say(f"Waiting for the services to report healthy (up to {wait // 60} min)...")
    bad = wait_healthy(wait)
    if bad:
        say("  not healthy yet: " + ", ".join(bad))
        say("  Look at: scripts/stack ps   and   scripts/stack logs <service>")
        return 1
    say("  all services are running and healthy.")
    next_steps(settings_now(), notes)
    return 0


def cmd_check(_args: list[str]) -> int:
    facts = machine_facts()
    errors, warnings, size = check_machine(facts)
    say(f"Docker {'.'.join(map(str, facts['docker'])) or 'missing'}, Compose "
        f"{'.'.join(map(str, facts['compose'])) or 'missing'}, {facts['ram_mb']} MB memory, "
        f"{facts['disk_gb']:.0f} GB free, user id {facts['uid']}")
    for w in warnings:
        say(f"warning: {w}")
    for e in errors:
        say(f"PROBLEM: {e}")
    if size:
        say("The graph would get: " + size["MEMGRAPH_MEMORY_LIMIT_MB"] + " MB (container limit "
            + size["MEMGRAPH_MEM_LIMIT"] + ")"
            + ("" if size["GATEWAY_BROWSER"] == "1" else "; no browser in the assistant"))
    say("This machine is ready." if not errors else "Fix the problems above first.")
    return 1 if errors else 0


def cmd_telegram_id(_args: list[str]) -> int:
    token = parse_env(read_file(SECRETS_ENV)).get("TELEGRAM_BOT_TOKEN") or getpass.getpass("Bot token: ").strip()
    found = discover_telegram_id(token, settings_now().get("TELEGRAM_API_ROOT", ""))
    say(f"TELEGRAM_OWNER_ID={found}")
    return 0


# ============================================================================ modules: commands

def cmd_module(args: list[str]) -> int:
    refuse_legacy()
    settings = settings_now()
    enabled = csv(settings.get("MODULES", ""))
    action = args[0] if args else "list"
    if action == "list":
        have = secret_names()
        say(f"{'module':<10} {'on':<4} {'state':<13} what it adds")
        for name, spec in MODULES.items():
            need = [k for k in spec["secrets"] if k not in have]
            extra = (f"  [needs: {', '.join(spec['requires'])}]" if spec["requires"] else "") + \
                    ("  [requires upstream licence]" if name in LICENCE_NOTICES else "") + \
                    (f"  [secrets missing: {', '.join(need)}]" if need else "")
            state, limits = STATES[name]
            say(f"{name:<10} {'yes' if name in enabled else '-':<4} {state:<13} {spec['what']}{extra}")
            if state != "proven":
                say(f"{'':<29} {state}: {limits}")
        say("\ncore (always on): the Telegram assistant, the knowledge graph, the vault, the scheduler")
        say("Maps Timeline is not a module: three scripts over an export (docs/modules/timeline.md; experimental).")
        say("State = what the from-scratch install test shows (docs/INSTALL.md, section 6).")
        return 0
    if action == "login" and args[1:2] == ["circles"]:
        return circles_login(settings, args[2:])
    if action == "status" and args[1:2] == ["circles"]:
        return circles_status(settings)
    if len(args) < 2 or args[1] not in MODULES:
        raise Stop(f"usage: ./install module {action} NAME   (names: {', '.join(MODULES)})")
    name = args[1]
    if action == "add":
        new = with_requirements(enabled + [name])
        added = [m for m in new if m not in enabled]
        asker = Asker(None if sys.stdin.isatty() else {})
        for line in licence_notices(added):
            say(line)
        if asker.interactive and licence_notices(added) and not asker.yes("LICENCE_NOTICE", "Build it anyway?", default=False):
            raise Stop("nothing changed")
        have, values = secret_names(), {}
        for mod, keys in missing_secrets(added, have).items():
            for key in keys:
                value = asker.ask(key, f"{key} (for {mod}; empty to add it later)", secret=True)
                if value:
                    values[key] = value
        if values:
            set_secrets(values)
        set_settings({"MODULES": ",".join(new)})
        if "circles" in added and not settings_now().get("CIRCLES_ENROL"):
            set_settings({"CIRCLES_ENROL": "app"})      # one tap in the app; ./install set CIRCLES_ENROL=terminal undoes it
        say(f"MODULES is now: {', '.join(new)}" + (f"  (added {', '.join(added)})" if len(added) > 1 else ""))
        for mod in [name] if name in enabled else added:
            module_questions(mod, asker)
        if "--no-start" not in args:
            apply(settings_now())
            bad = wait_healthy(300)
            say("  all services are running and healthy." if not bad else "  not healthy yet: " + ", ".join(bad))
            for mod in [name] if name in enabled else added:
                module_setup(mod, settings_now())
        fmt = {**settings_now(), "STATE": settings.get("STATE_DIR") or os.path.join(ROOT, "state")}
        for mod in added:
            say(f"\n{mod}: " + MODULES[mod]["next"].format_map(_Blank(fmt)))
            if STATES[mod][0] != "proven":
                say(f"  {STATES[mod][0]}: {STATES[mod][1]}")
        still = missing_secrets(added, secret_names())
        for mod, keys in still.items():
            say(f"  {mod} still needs: {', '.join(keys)}  (./install secret KEY)")
        return 0
    if action == "remove":
        if name not in enabled:
            say(f"{name} is not on")
            return 0
        needed_by = dependents(name, enabled)
        if needed_by:
            raise Stop(f"{name} is needed by: {', '.join(needed_by)}. Remove those first.")
        new = [m for m in enabled if m != name]
        services = lambda: set((stack("config", "--services", check=False, quiet=True).stdout or "").split())  # noqa: E731
        before = services()
        set_settings({"MODULES": ",".join(new)})
        gone = sorted(before - services())
        if gone and "--no-start" not in args:
            # Their profile is no longer active, so name it once more to reach them.
            stack("--profile", name, "--profile", "google", "--profile", "authelia", "rm", "-sf", *gone,
                  check=False, quiet=True, timeout=300)
            say(f"stopped and removed: {', '.join(gone)}")
        if name == "federation" and "--no-start" not in args:
            # desk-core's peers routes and desk-egress's federation client go with it: their settings changed
            stack("up", "-d", "--no-build", "--no-deps", "desk-core", "desk-egress", quiet=True, timeout=300)
        say(f"MODULES is now: {', '.join(new) or '(core only)'}. The module's data was not touched.")
        return 0
    if action == "login":
        return module_login(name, settings)
    raise Stop("usage: ./install module list|add|remove|login NAME, or ./install module status circles")


def backup_target(remote: str, data_dir: str) -> str:
    """'' when BACKUP_REMOTE can be used, else what is wrong with it. A directory is allowed
    only where the backup container may write."""
    if not remote:
        return "BACKUP_REMOTE is not set"
    if remote.startswith("/"):
        base = os.path.join(data_dir, "backups") + "/"
        return "" if os.path.normpath(remote).startswith(base) else \
            f"a directory target must be under {base} (mount the other disk there)"
    return "" if re.fullmatch(r"[A-Za-z0-9_.-]+:.+", remote) else "expected <rclone remote>:<bucket or path>"


def module_questions(name: str, asker: "Asker") -> None:
    """Settings a module needs beyond secrets, asked when it is added."""
    settings = settings_now()
    if name == "backup" and not settings.get("BACKUP_REMOTE"):
        local = os.path.join(settings.get("DATA_DIR", ""), "backups", "repo")
        value = asker.ask("BACKUP_REMOTE", "Where do backups go? An rclone remote as <remote>:<bucket> (create it with "
                          "./install module login backup), or a directory under the data directory for a copy "
                          "on this machine", default=local) if asker.interactive else ""
        if value:
            set_settings({"BACKUP_REMOTE": value})
    if name == "whatsapp" and asker.interactive:
        values = {}
        if not settings.get("WHATSAPP_BACKUP_EMAIL"):
            values["WHATSAPP_BACKUP_EMAIL"] = asker.ask(
                "WHATSAPP_BACKUP_EMAIL", "Google account WhatsApp backs up to (WhatsApp > Settings > Chats > Chat backup)")
        if not settings.get("WHATSAPP_NUMBERS"):
            values["WHATSAPP_NUMBERS"] = asker.ask(
                "WHATSAPP_NUMBERS", "Your WhatsApp phone number, digits only with the country code (several: separated by spaces)",
                check=lambda v: None if re.fullmatch(r"\d{7,15}( \d{7,15})*", v) else "digits only, e.g. 15550100199")
        set_settings({k: v for k, v in values.items() if v})
    if name == "logins":
        logins_questions(asker, settings)


def login_providers():
    """selfadmin/vaults: the password managers logins can use (stdlib only, nothing runs on import)."""
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    import selfadmin.vaults as vaults
    return vaults


def logins_questions(asker: "Asker", settings: dict[str, str]) -> None:
    """Which password manager, its settings, then what the owner does for it."""
    v = login_providers()
    names = v.names()
    choice = asker.ask("LOGINS_PROVIDER", f"Password manager the logins come from ({', '.join(names)}; "
                       "compare them: scripts/logins providers)", default=settings.get("LOGINS_PROVIDER") or v.DEFAULT,
                       check=lambda x: None if x in names else v.REMOVED.get(x) or "one of: " + ", ".join(names))
    cls = v.provider_class(choice)
    values = {"LOGINS_PROVIDER": choice}
    for key, question, default in cls.questions:
        value = asker.ask(key, question, default=settings.get(key) or default)
        if value or key in settings:
            values[key] = value
    set_settings(values)
    say(f"  logins: {cls.title}. What to do, in order (docs/modules/logins.md):")
    for n, step in enumerate(cls.setup_steps, 1):
        say(f"    {n}. {step}")


def module_setup(name: str, settings: dict[str, str]) -> None:
    """One-time preparation after a module's containers and images exist."""
    if name == "backup":
        problem = backup_target(settings.get("BACKUP_REMOTE", ""), settings.get("DATA_DIR", ""))
        if problem:
            say(f"  backup: {problem}. Set it in config/instance.env, then ./install module add backup again.")
            return
        r = run([sys.executable, os.path.join(ROOT, "scripts", "backup.py"), "init"], check=False)
        take_ownership(settings)
        if r.returncode != 0:
            raise Stop("backup: the repository could not be created (see above). A remote must exist in "
                       "rclone's config first: ./install module login backup")
        say("  backup: the repository is ready.")


def suslik_login(settings: dict[str, str]) -> int:
    """Print the pairing links for the apps (contract: landing link and suslik:// link).

    The code is shown only inside the links: neither app has a field to type a bare code into."""
    host = settings.get("SUSLIK_PUBLIC_NAME", "")
    if not host:
        raise Stop("set SUSLIK_PUBLIC_NAME in config/instance.env first: the apps pair with that name")
    r = stack("exec", "-T", "suslik-gateway", "suslik-admin", "pair-code", check=False, quiet=True)
    try:
        made = json.loads((r.stdout or "").strip().splitlines()[-1])
        code, expires = str(made["pair_code"]), int(made["pair_expires"])
    except (ValueError, KeyError, IndexError, TypeError):
        raise Stop("the Suslik server did not make a pairing code (is it running? ./install status)")
    origin = f"https://{host}"
    left = max(0, expires - int(time.time())) // 60
    when = time.strftime("%H:%M %Z", time.localtime(expires)).strip()      # the server's zone, said
    say(f"Pair an app with this server (one use per device, valid until {when}; about {left} minutes):\n"
        f"  Open on the phone:  {origin}/pair?code={code}\n"
        f"  App link:           suslik://pair?server={urllib.parse.quote(origin, safe='')}&code={code}\n"
        "  (On a Mac, paste the app link into the sign-in screen's server field.)")
    return 0


def whatsapp_login_number(args: list[str]) -> str:
    """`./install module login whatsapp [--number N]`: the number whose Google account to sign in ('' = the default)."""
    if not args:
        return ""
    if len(args) == 2 and args[0] == "--number" and re.fullmatch(r"\d{7,15}", args[1]):
        return args[1]
    raise Stop("usage: ./install module login whatsapp [--number <digits with the country code>]")


def whatsapp_email(settings: dict[str, str], number: str = "") -> str:
    """The Google account a number backs up to: WHATSAPP_BACKUP_EMAIL_<number>, else WHATSAPP_BACKUP_EMAIL."""
    return (settings.get(f"WHATSAPP_BACKUP_EMAIL_{number}") if number else "") or settings.get("WHATSAPP_BACKUP_EMAIL", "")


def telegram_login_label(args: list[str], settings: dict[str, str]) -> str:
    """The account `./install module login telegram [LABEL | --account LABEL]` signs in: main without one;
    another label must be in TELEGRAM_ACCOUNTS."""
    rest = [a for a in args if a != "--account"]
    label = rest[0] if rest else "main"
    listed = [x.strip() for x in settings.get("TELEGRAM_ACCOUNTS", "").split(",") if x.strip()]
    if label != "main" and (not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", label) or label not in listed):
        raise Stop(f"'{label}' is not in TELEGRAM_ACCOUNTS: add it to that line of config/instance.env first "
                   "(labels: lowercase letters, digits and -, at most 32)")
    return label


# The Telegram application the backup signs in and runs as (docs/modules/telegram.md): the owner's own, never one
# built into the export tool (Telegram ends a session of Telegram Desktop's api_id 2040 that runs from a server).
TELEGRAM_APP_KEYS = ("TG_API_ID", "TG_API_HASH")
TELEGRAM_APP_STEPS = ("Telegram signs the backup in with your own Telegram application. Create it once: open "
                      "https://my.telegram.org, sign in with your phone number, choose API development tools and "
                      "fill in App title and Short name (any words, for example Suslik backup and suslikbackup), "
                      "Platform Desktop, then Create application.")
# what the apps say (Settings ▸ Connections ▸ Telegram account asks for the two keys by these labels)
TELEGRAM_APP_HELP = (TELEGRAM_APP_STEPS + " Copy App api_id (a number) into Telegram api_id and App api_hash "
                     "(32 characters) into Telegram api_hash, then sign in again.")


CIRCLES_LOGIN_FLAGS = ("--reset-approvers", "--new-recovery-code")


def circles_login(settings: dict[str, str], flags: list[str]) -> int:
    """The circles genesis on the host (frontdesk/genesis.py; suslik/docs/API.md "The state, and the genesis"): the
    component keys, the enrolment QR text and typed code, the app's bundle, the fingerprint compared here, anchor/.
    It runs in suslik-connect's image (Python with cryptography), with the data directory at its host path, so the
    files it writes are the ones the front desk reads. An experimental instance has no suslik-connect:
    circles_login_experimental."""
    bad = [f for f in flags if f not in CIRCLES_LOGIN_FLAGS]
    if bad:
        raise Stop(f"usage: ./install module login circles [{' | '.join(CIRCLES_LOGIN_FLAGS)}]")
    data = settings.get("DATA_DIR", "")
    if not data:
        raise Stop("DATA_DIR is not set in config/instance.env")
    # two installations may share this machine, and the command is the same in both: say which, before any code
    main = settings.get("EXPERIMENTAL_OF_PROJECT", "") if settings.get("EXPERIMENTAL_OF_DATA_DIR") else ""
    which = f"{settings.get('COMPOSE_PROJECT_NAME', 'mybot')} in {ROOT}" + \
            (f" (the experimental instance beside {main or 'the main one'})" if settings.get("EXPERIMENTAL_OF_DATA_DIR") else "")
    if not stack_init().circles_on(lambda k, d="": settings.get(k) or d, set(csv(settings.get("MODULES", "")))):
        raise Stop(f"circles is not switched on in {which}: nothing was started and nothing written")
    if settings.get("EXPERIMENTAL_OF_DATA_DIR"):     # before any write: its folders must not be the main instance's
        version = out_of(["docker", "compose", "version", "--short"])
        if run([sys.executable, os.path.join(ROOT, "scripts", "experimental.py"), "check-settings", version],
               check=False).returncode:
            raise Stop(f"the settings of {which} could touch the main instance (the reason is above): nothing was "
                       "started and nothing written")
    if "--reset-approvers" in flags:
        close_app_path(settings)
    say(f"Setting up circles for {which}.\nIts data: {os.path.join(data, 'circles')}")
    if settings.get("EXPERIMENTAL_OF_DATA_DIR"):
        return circles_login_experimental(settings, flags)
    os.makedirs(os.path.join(data, "circles"), mode=0o700, exist_ok=True)
    take_ownership(settings)
    rc = 1
    try:
        rc = stack("run", "--rm", "--no-deps", "-e", f"CIRCLES_DIR={os.path.join(data, 'circles')}", "suslik-connect",
                   "python3", "frontdesk/genesis.py", "login", *flags, check=False).returncode
        return rc
    finally:        # expired, refused or Ctrl-C: suslik-connect answers the app path again at once (it reads the setting)
        if rc and app_enrol_open(settings_now()):
            say(APP_PATH_OPEN)


APP_PATH_OPEN = "Circles is not set up: the app can set it up again (Settings ▸ Circles, CIRCLES_ENROL=app)."


def close_app_path(settings: dict[str, str]) -> None:
    """`--reset-approvers`: the owner lost the code and every device, maybe a phone still signed in to this server.
    Until a genesis is written again, the app path would let any signed-in app set circles up and be its only
    approver, so it closes here on the host before anything else: CIRCLES_ENROL=terminal, written for good (an
    expired or interrupted login must not reopen it), and circles-enrol stopped. Only `./install set
    CIRCLES_ENROL=app` opens it again (frontdesk/genesis.py app_path)."""
    if settings.get("CIRCLES_ENROL") != "terminal":
        set_settings({"CIRCLES_ENROL": "terminal"})
        settings["CIRCLES_ENROL"] = "terminal"
    if settings.get("EXPERIMENTAL_OF_DATA_DIR"):
        quiet_remove(f"{settings.get('COMPOSE_PROJECT_NAME', '')}-{ENROL_SERVICE}-1")
    say("The app path is closed (CIRCLES_ENROL=terminal): from now on only a login in this terminal sets circles up,\n"
        "never a tap in the app. A lost phone stays signed in to this server until you sign it out: unpair the lost\n"
        "phone first (the app's list of signed-in devices, on another phone). The one tap opens again only with\n"
        "./install set CIRCLES_ENROL=app.")


def circles_status(settings: dict[str, str]) -> int:
    """`./install module status circles`: whether circles is set up, and its set-up number, the one the app shows in
    Settings ▸ Circles (frontdesk/genesis.py status). Read where the login runs (Python with cryptography), from this
    installation's own data; nothing is written and nothing is pulled. 0 when set up."""
    data = settings.get("DATA_DIR", "")
    if not data:
        raise Stop("DATA_DIR is not set in config/instance.env")
    if not stack_init().circles_on(lambda k, d="": settings.get(k) or d, set(csv(settings.get("MODULES", "")))):
        say("Circles is not switched on here: ./install module add circles")
        return 2
    how = ["-e", f"SETUP_ORIGIN={settings.get('SETUP_ORIGIN') or 'linux'}",
           "-e", f"CIRCLES_ENROL={settings.get('CIRCLES_ENROL', '')}"]
    if settings.get("EXPERIMENTAL_OF_DATA_DIR"):
        return stack("run", "--rm", "--no-deps", "--pull", "never", *how, LOGIN_SERVICE, "genesis.py", "status",
                     check=False).returncode
    return stack("run", "--rm", "--no-deps", *how, "-e", f"CIRCLES_DIR={os.path.join(data, 'circles')}",
                 "suslik-connect", "python3", "frontdesk/genesis.py", "status", check=False).returncode


def stack_init():
    """scripts/stack-init.py, for the rules it and this script share."""
    spec = importlib.util.spec_from_file_location("stack_init", os.path.join(ROOT, "scripts", "stack-init.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SETUP_SERVICE, LOGIN_SERVICE, ENROL_SERVICE = "circles-setup", "circles-login", "circles-enrol"
SETUP_LAST_LOOK_S = 6          # the app asks every 2 s: it still sees how the login ended


def circles_login_experimental(settings: dict[str, str], flags: list[str]) -> int:
    """The circles genesis on an experimental instance (stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml): the login
    in the front desk's own image, and beside it, only while it runs, the small service that takes the app's bundle
    from the gateway. Nothing is pulled or built: ship delivered the image. Only this instance's own circles
    directories are made or handed over (never take_ownership: the notes may be the main instance's)."""
    project = settings.get("COMPOSE_PROJECT_NAME", "")
    login, setup, enrol = f"{project}-{LOGIN_SERVICE}", f"{project}-{SETUP_SERVICE}-1", f"{project}-{ENROL_SERVICE}-1"
    one = circles_lock()                    # held until this ends, however it does
    if one is None:
        raise Stop("a set-up of circles is already open in another terminal: finish it there, or stop it with "
                   "Ctrl-C")
    if run([sys.executable, os.path.join(ROOT, "scripts", "stack-init.py"), "--front-desk"], check=False).returncode:
        raise Stop("circles may not run here (the reason is above)")

    def interrupted(*_):
        raise KeyboardInterrupt
    before = {s: signal.signal(s, interrupted) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        # what a killed command left behind: its session, which the app would see until the new one opens, and its login
        try:
            os.unlink(os.path.join(settings["DATA_DIR"], "circles", "enrol", "session.json"))
        except FileNotFoundError:
            pass
        # and the app path, which has circles-setup's address: while a login runs, only its session is answered
        quiet_remove(login, enrol)
        if stack("up", "-d", "--pull", "never", "--no-build", "--no-deps", "--wait", "--wait-timeout", "60", SETUP_SERVICE,
                 check=False).returncode:
            raise Stop(f"{SETUP_SERVICE} did not start, so the app could not reach this login. Its image is the front "
                       "desk's, which the deploy brings: deploy this release first (scripts/experimental.py ship)")
        rc = stack("run", "--rm", "--no-deps", "--pull", "never", "--name", login, LOGIN_SERVICE, "genesis.py", "login", *flags,
                   check=False).returncode
        time.sleep(SETUP_LAST_LOOK_S)
        return rc
    finally:
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)                   # a second Ctrl-C must not leave the service running
        quiet_remove(login, setup)
        # CIRCLES_ENROL=app as the file says now (`./install set` may have changed it meanwhile; --reset-approvers
        # wrote terminal), and still not set up: the app path, open again
        if app_enrol_open(settings_now()):
            say(APP_PATH_OPEN if start_app_path() else f"Circles is not set up, and {ENROL_SERVICE} did not start again: "
                "the app cannot set it up until the front desk starts (scripts/experimental.py front-desk).")
        for s, h in {**before, signal.SIGINT: signal.default_int_handler}.items():
            signal.signal(s, h)
        os.close(one)


def app_enrol_open(settings: dict[str, str]) -> bool:
    """Does the app path wait for the app here: CIRCLES_ENROL=app, and no genesis in anchor/ (frontdesk/genesis.py)?"""
    return settings.get("CIRCLES_ENROL") == "app" and not os.path.exists(
        os.path.join(settings.get("DATA_DIR", ""), "circles", "anchor", "genesis.cbor"))


def start_app_path() -> bool:
    """circles-enrol, up (an experimental instance; the caller holds circles_lock and checked app_enrol_open)."""
    try:
        return stack("up", "-d", "--pull", "never", "--no-build", "--no-deps", ENROL_SERVICE, check=False,
                     quiet=True, timeout=180).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def circles_lock() -> int | None:
    """The lock on scripts/ that a circles set-up in the terminal holds while it runs: circles-setup and circles-enrol
    share one address, so whatever starts circles-enrol takes it too (cmd_set; scripts/experimental.py
    circles_app_path). None when another holds it. Nothing is written."""
    fd = os.open(os.path.join(ROOT, "scripts"), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def app_path_follows(settings: dict[str, str]) -> None:
    """`./install set CIRCLES_ENROL=...` on an experimental instance. circles-enrol has the profile experimental-off,
    which `scripts/stack config` never lists, so the recreate in cmd_set never sees it: it goes here, whatever ran, and
    comes back only for app while circles is not set up. A login open in a terminal holds the address and reads the
    setting when it ends."""
    lock = circles_lock()
    if lock is None:
        say("A set-up of circles is open in a terminal: it follows the new CIRCLES_ENROL when it ends.")
        return
    try:
        quiet_remove(f"{settings.get('COMPOSE_PROJECT_NAME', '')}-{ENROL_SERVICE}-1")
        if app_enrol_open(settings):
            say(f"{ENROL_SERVICE} started: the app can set circles up (Settings ▸ Circles)." if start_app_path() else
                f"{ENROL_SERVICE} did not start: the app cannot set circles up until the front desk starts "
                "(scripts/experimental.py front-desk).")
        elif os.path.exists(os.path.join(settings.get("DATA_DIR", ""), "circles", "anchor", "genesis.cbor")):
            say(f"Circles is set up already: {ENROL_SERVICE} has nothing to do.")
        else:
            say(f"{ENROL_SERVICE} stopped: only ./install module login circles sets circles up here.")
    finally:
        os.close(lock)


def quiet_remove(*containers: str) -> None:
    subprocess.run(["docker", "rm", "-f", *containers], capture_output=True, text=True, check=False)


def module_login(name: str, settings: dict[str, str]) -> int:
    project = settings.get("COMPOSE_PROJECT_NAME", "mybot")
    if name == "whatsapp":
        number = whatsapp_login_number(sys.argv[4:])
        email = whatsapp_email(settings, number)
        if not email:
            raise Stop("set WHATSAPP_BACKUP_EMAIL in config/instance.env first (./install module add whatsapp asks for it)")
        if number:
            say(f"WhatsApp +{number} backs up to {email}.")
        take_ownership(settings)
        say("Signing the importer in to the Google account that holds the WhatsApp backup. Google has no\n"
            "ordinary consent screen for this storage: the tool prints the steps (sign in in a browser, copy\n"
            "one cookie, paste it here). The resulting token is stored in\n"
            f"{settings.get('WHATSAPP_DATA_DIR')}/tokens/ (mode 700) and reads that account's app backups only.")
        stack("build", "whatsapp-importer", quiet=True, timeout=3600)
        return stack("run", "--rm", "whatsapp-importer", "wabdd", "token", email, "--master-token",
                     f"/wa/tokens/{email}_master.txt", check=False).returncode
    if name == "backup":
        os.makedirs(os.path.join(settings.get("DATA_DIR", ""), "backups", "config"), mode=0o700, exist_ok=True)
        take_ownership(settings)
        say("rclone's own setup: create a remote for a PRIVATE bucket or folder, name it, then quit. Its\n"
            f"credentials are stored in {settings.get('DATA_DIR')}/backups/config/rclone.conf (mode 600).")
        stack("build", "backup", quiet=True, timeout=3600)
        return stack("run", "--rm", "backup", "rclone", "config", check=False).returncode
    if name == "telegram":
        if not set(TELEGRAM_APP_KEYS) <= secret_names():
            raise Stop(TELEGRAM_APP_STEPS + " Then ./install secret TG_API_ID (App api_id) and ./install secret "
                       "TG_API_HASH (App api_hash), and ./install module login telegram again.")
        base = settings.get("TELEGRAM_BACKUP_DIR", "")
        home, label = base, telegram_login_label(sys.argv[4:], settings)
        if label != "main":       # an extra account (docs/modules/telegram.md, "Several accounts")
            home = os.path.join(base, "accounts", label)
            for sub in ("config", "data", "logs", "vault"):
                os.makedirs(os.path.join(home, sub), exist_ok=True)
        for sub in ("config", "data", "logs", "vault", "home"):
            os.makedirs(os.path.join(base, sub), exist_ok=True)
        take_ownership(settings)
        say(("Signing the backup tool in to YOUR Telegram account (not the bot)" if label == "main" else
             f"Signing the backup tool in to your Telegram account '{label}'") +
            ". A QR code appears: scan it in\nTelegram > Settings > Devices > Link Desktop Device"
            + (", in the app signed in to that account" if label != "main" else "") + ". The session is stored in\n"
            f"{home}/config/session — whoever has that file can read your account; it is never uploaded.")
        fetch_images(settings, "telegram-backup")
        # never beside a backup run that is using this session (telegram-backup/bin/_common.sh, the session lock)
        with open(os.path.join(home, "config", ".session.lock"), "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                say("The Telegram backup is using this account's session right now; sign in again when it has "
                    "finished (a few minutes).")
                return 1
            rc = stack("run", "--rm", "telegram-backup", "bin/tdl", "login", "-T", "qr", "--storage",
                       f"type=bolt,path={home}/config/session", check=False).returncode
            if rc == 0:      # signed in again: Telegram's "signed out" (the backup wrote it) is over
                try:
                    os.unlink(os.path.join(home, "config", "signed-out.json"))
                except FileNotFoundError:
                    pass
            return rc
    if name in ("gmail", "calendar"):
        return run([sys.executable, os.path.join(ROOT, "scripts", "google-link.py"), *sys.argv[4:]],
                   check=False).returncode
    if name == "tailnet":
        return run(["docker", "exec", "-it", f"{project}-ts-openclaw-1", "tailscale", "up"], check=False).returncode
    if name == "sync":
        port = settings.get("EDGE_HTTP_PORT", "8080")
        url = (f"https://{settings.get('SYNC_DOMAIN') or 'sync.' + settings.get('DOMAIN', '')}"
               if settings.get("AUTH_MODE") == "domain" else f"http://127.0.0.1:{port}/sync")
        say(f"Self-hosted LiveSync settings\n  URI:       {url}\n  Database, user, password and end-to-end "
            "passphrase: the lines LIVESYNC_DB, COUCHDB_USER,\n  COUCHDB_PASSWORD and LIVESYNC_PASSPHRASE in "
            f"{ROOT}/.env (read them there; they are not printed).\n  Steps for each device: docs/modules/sync.md")
        return 0
    if name == "logins":
        return run([sys.executable, os.path.join(ROOT, "scripts", "logins"), "login", *sys.argv[4:]],
                   check=False).returncode
    if name == "suslik":
        return suslik_login(settings)
    say(f"{name} has no sign-in step. " + MODULES[name]["next"].format_map(_Blank(settings)))
    return 0


# ============================================================================ doctor

def _check(ok: bool, text: str, fix: str = "", advice: bool = False) -> bool:
    """One line per check. `advice` marks something to do that is not a fault."""
    mark = "ok" if ok else ("todo" if advice else "FAIL")
    say(f"  [{mark}] {text}" + (f"\n         -> {fix}" if not ok and fix else ""))
    return ok


def telegram_bot_report(have: set[str], settings: dict[str, str]) -> tuple[bool, str, str]:
    """Doctor's Telegram line (ok, text, fix). Telegram is optional (an install from the setup page has
    none; the Suslik apps reach the assistant): only half of it is a fault, the same pairs ./install
    itself refuses: a bot token without the owner's id, or the id without a token."""
    token, owner = "TELEGRAM_BOT_TOKEN" in have, bool(settings.get("TELEGRAM_OWNER_ID", ""))
    if token and owner:
        return True, "Telegram bot: token and your Telegram id are set", ""
    if not token and not owner:
        return True, "Telegram bot: none (optional; the Suslik apps reach the assistant)", ""
    if token:
        return False, "Telegram bot: the token is set but TELEGRAM_OWNER_ID is not", \
            "./install telegram-id finds it; put it in config/instance.env"
    return False, "Telegram bot: TELEGRAM_OWNER_ID is set but the bot token is not", \
        "./install secret TELEGRAM_BOT_TOKEN (from @BotFather), or empty TELEGRAM_OWNER_ID for no Telegram"


def subscription_memory_report(settings: dict[str, str], state_path: str | None = None,
                               now: float | None = None) -> tuple[bool, str, str]:
    """Doctor's line for memory on a Claude subscription (ok, text, fix): what reads facts on it, and whether the
    memory jobs' cap holds them now (graphiti-feeder/subscription_cap.py; standard library, read without the lock)."""
    import importlib.util
    path = os.path.join(ROOT, "graphiti-feeder", "subscription_cap.py")
    spec = importlib.util.spec_from_file_location("subscription_cap_doctor", path)
    cap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cap)
    env = {**settings, "SUBSCRIPTION_CAP_STATE": state_path or os.path.join(ROOT, "data", "graph-subcap", "state.json")}
    cfg = cap.Config(env)
    what = " and ".join(w for w, on in (
        ("what the assistant saves while you chat", extraction_provider(settings) == "claude-subscription"),
        ("the import of your chats and mail", imports_on_subscription(settings))) if on)
    head = f"graph memory reads facts on your Claude subscription, no API key needed ({what})"
    st = cap.read_state(cfg.state)
    paused = cap.pause_of(st, cfg, time.time() if now is None else now)
    if paused is None:
        share = f"; {float(st.get('share') or 0):.0%} of the week used of its {cfg.share_cap:.0%}" if st else ""
        return True, head + share, ""
    reason, until = paused
    return False, f"{head}; paused until {cap.fmt_time(until)}: {reason}", \
        "it goes on by itself then, and what you saved meanwhile is kept and goes in; to go on sooner, raise the " \
        "memory cap in the app (Memory ▸ Your cap)"


def doctor_core(settings: dict[str, str], states: dict) -> bool:
    ok = True
    have = secret_names()
    merged = {**parse_env(read_file(EXAMPLE_ENV)), **settings}
    for problem in validate_settings(merged):
        ok &= _check(False, problem)
    ok &= _check(*telegram_bot_report(have, merged))
    plan = llm_plan(have, merged)
    ok &= _check(not plan["errors"], "a model key for the assistant is set", "; ".join(plan["errors"]))
    for key in graph_keys(merged):
        _check(key in have, {"OPENAI_API_KEY": "OpenAI", "ANTHROPIC_API_KEY": "Anthropic"}.get(key, key)
               + " key for graph memory is set",
               f"the graph cannot store or search without it: ./install secret {key}", advice=True)
    if extraction_provider(merged) == "claude-subscription" or imports_on_subscription(merged):
        _check(*subscription_memory_report(merged), advice=True)
    ok &= _check(*openclaw_version.doctor(openclaw_version.Context()))
    for svc in ("openclaw-gateway", "memgraph", "graphiti-mcp", "graphiti-proxy", "graph-tools",
                "graph-tools-proxy", "scheduler", "docker-proxy"):
        state, health = states.get(svc, ("missing", ""))
        ok &= _check(state == "running" and health in ("", "healthy"), f"{svc}: {state}{' / ' + health if health else ''}",
                     f"scripts/stack logs {svc}")
    project = settings.get("COMPOSE_PROJECT_NAME", "mybot")
    r = run(["docker", "exec", f"{project}-scheduler-1", "python3", "stack/scheduler/scheduler.py", "--list"],
            check=False, quiet=True)
    failed = [l.split()[0] for l in (r.stdout or "").splitlines() if re.search(r"\bfail", l, re.I)]
    ok &= _check(r.returncode == 0 and not failed, "scheduler jobs" + (f": failing {', '.join(failed)}" if failed else ""),
                 "DATA_DIR/home/.local/state/suslik/scheduler/logs/<job>.log")
    return ok


def module_jobs(name: str, manifest_text: str | None = None) -> list[str]:
    """Names of the scheduler's jobs of one module, read from config/jobs.toml (jobs marked
    runner = "host" are not the scheduler's)."""
    text = read_file(os.path.join(CONFIG, "jobs.toml")) if manifest_text is None else manifest_text
    out = []
    for block in re.split(r"(?m)^(?=\[jobs\.)", text):
        head = re.match(r"\[jobs\.([a-z0-9-]+)\]", block)
        if head and re.search(rf'(?m)^module = "{re.escape(name)}"$', block) \
                and not re.search(r'(?m)^runner = "host"$', block):
            out.append(head.group(1))
    return out


def job_report(state: dict, now: float, paused: dict | None = None, heartbeat: float | None = None) -> tuple[str, str]:
    """('ok' | 'todo' | 'FAIL', text) for one job's state file (scripts/job_view.py, the words the apps and
    the health monitor use too). A job that never ran is not a fault; a job whose last run failed is, and so is a
    run marked running that no scheduler runs any more. A run waiting for the memory cap is paused, not running;
    a run that did part of its work on purpose (a phone still without its key) is to look at, not a failure."""
    v = job_view.view(state, now, paused, heartbeat)
    return v["mark"], v["text"]


def doctor_jobs(name: str, settings: dict[str, str]) -> bool:
    """One line per job of the module: did its last run in the scheduler succeed?"""
    ok = True
    base = os.path.join(settings.get("DATA_DIR", ""), "home", ".local", "state", "suslik", "scheduler")
    for job in module_jobs(name):
        v = job_view.read(base, job)
        mark, text = v["mark"], v["text"]
        project = settings.get("COMPOSE_PROJECT_NAME", "mybot")
        fix = (f"docker exec {project}-scheduler-1 python3 stack/scheduler/scheduler.py --once {job}"
               if v["status"] == "never" else f"log: {base}/logs/{job}.log")
        _check(mark == "ok", f"job {job}: {text}", fix, advice=(mark == "todo"))
        ok &= mark != "FAIL"
    return ok


def read_status(data_dir: str, name: str) -> dict:
    try:
        return json.loads(read_file(os.path.join(data_dir, "home", ".local", "state", "suslik", name)) or "{}")
    except ValueError:
        return {}


def backup_report(st: dict, now: float) -> list[tuple[bool, str, str, bool]]:
    """(ok, text, fix, advice-only) lines from scripts/backup.py's status file."""
    run_it = "docker exec <project>-scheduler-1 python3 stack/scheduler/scheduler.py --once bot-backup"
    if not st.get("last_backup_ok") and not st.get("last_backup_failed"):
        return [(False, "no backup has run yet", run_it, True)]
    out = []
    age = (now - st.get("last_backup_ok", 0)) / 3600
    result = st.get("last_backup_result")
    good = result == "ok" and age < 26
    text = f"last backup: {result}" + (f", {age:.0f} h ago" if st.get("last_backup_ok") else ", none has succeeded")
    if result == "partial":
        text += " (the graph dump was skipped: " + str(st.get("graph_dump_skipped", ""))[:120] + ")"
    if result == "failed":
        text += ": " + str(st.get("last_backup_error", ""))[:200]
    out.append((good, text, "scheduler log: <data>/home/.local/state/suslik/scheduler/logs/bot-backup.log", False))
    test = st.get("last_restore_test") or {}
    counts = test.get("restored_counts") or {}
    restored = st.get("last_restore_result") == "ok"
    detail = (f"graph counts match ({counts.get('entities')} entities, {counts.get('nodes')} nodes), "
              f"{test.get('sqlite_checked')} SQLite copies, {test.get('files_checksummed')} checksums"
              + (f"; {len(test['sqlite_unverified'])} SQLite copies use features this SQLite lacks and were "
                 "compared by checksum only" if test.get("sqlite_unverified") else "")) if restored \
        else "; ".join(test.get("problems") or [str(test.get("error", "it has not run"))])[:300]
    out.append((restored, f"restore test: {st.get('last_restore_result', 'never run')} — {detail}",
                "python3 scripts/backup.py restore-test (inside the scheduler container)", False))
    if st.get("mirror_error"):
        out.append((False, "second copy (BACKUP_MIRROR) failed: " + str(st["mirror_error"])[:200], "check the mirror remote", False))
    return out


def own_image_here(service: str) -> bool:
    """Is the image of one of the stack's own services on this machine (built or pulled)?"""
    image = out_of([os.path.join(ROOT, "scripts", "stack"), "image-name", service])
    return bool(image and out_of(["docker", "image", "ls", "-q", image]))


def doctor_module(name: str, settings: dict[str, str], states: dict) -> bool:
    ok, have = True, secret_names()
    data, state_dir = settings.get("DATA_DIR", ""), settings.get("STATE_DIR") or os.path.join(ROOT, "state")
    running = lambda svc: states.get(svc, ("missing", ""))[0] == "running" and states[svc][1] in ("", "healthy")  # noqa: E731
    for key in MODULES[name]["secrets"]:
        ok &= _check(key in have, f"secret {key} is set", f"./install secret {key}")
    if name == "auth":
        ok &= _check(running("edge"), "auth proxy is running", "scripts/stack logs edge")
        if settings.get("AUTH_MODE", "local") == "domain":
            ok &= _check(running("authelia"), "login portal is running", "scripts/stack logs authelia")
        else:
            port = settings.get("EDGE_HTTP_PORT", "8080")
            code = 0
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}{settings.get('CONTROL_UI_PATH', '/secure/bot/admin')}/", timeout=5)
            except urllib.error.HTTPError as e:
                code = e.code
            except (urllib.error.URLError, OSError):
                code = -1
            ok &= _check(code == 401, f"the panel asks for a password on 127.0.0.1:{port}", "scripts/stack logs edge")
        for name_ in ("initial-password.txt", "initial-password-portal.txt"):
            _check(not os.path.exists(os.path.join(state_dir, "auth", name_)),
                   f"first-login file {name_} has been read and deleted",
                   f"store it, then delete {state_dir}/auth/{name_}", advice=True)
    elif name == "sync":
        ok &= _check(running("couchdb"), "CouchDB is healthy", "scripts/stack logs couchdb")
        ok &= _check(running("bridge"), "the bridge is running", "scripts/stack logs bridge")
    elif name == "media":
        conf = os.path.join(data, "media", "config")
        ok &= _check(os.path.exists(os.path.join(conf, "rclone.conf")) and os.path.exists(os.path.join(conf, "hmac.secret")),
                     "store keys and link secret exist", "scripts/stack-init.py")
        _check(not os.path.exists(os.path.join(conf, "KEY-BACKUP.txt")), "the key backup has been moved off this machine",
               f"copy {conf}/KEY-BACKUP.txt somewhere safe, then delete it here", advice=True)
        ok &= _check(running("media-proxy"), "media proxy is running", "scripts/stack logs media-proxy")
        ok &= _check(media_roundtrip(settings), "a file written to the store reads back identical",
                     "docs/modules/media.md")
    elif name == "telegram":
        home = settings.get("TELEGRAM_BACKUP_DIR", "")
        image = out_of([os.path.join(ROOT, "scripts", "stack"), "image-name", "telegram-backup"])
        pulled = settings.get("IMAGE_SOURCE", "build") == "pull"
        built = bool(image and out_of(["docker", "image", "ls", "-q", image]))
        ok &= _check(built, "backup image is here", f"scripts/stack {'pull' if pulled else 'build'} telegram-backup")
        ok &= _check({"TG_API_ID", "TG_API_HASH"} <= secret_names(), "your Telegram application is set (TG_API_ID, TG_API_HASH)",
                     "create one at my.telegram.org > API development tools, then ./install secret TG_API_ID and "
                     "./install secret TG_API_HASH (docs/modules/telegram.md)")
        extra = [x.strip() for x in settings.get("TELEGRAM_ACCOUNTS", "").split(",") if x.strip() not in ("", "main")]
        for label in extra:     # each extra account's own session (docs/modules/telegram.md, "Several accounts")
            if not built:
                break
            r = stack("run", "--rm", "-T", "-e", f"TELEGRAM_ACCOUNT={label}", "telegram-backup", "bash", "bin/daily.sh",
                      "--check", "--online", check=False, quiet=True, timeout=180)
            ok &= _check("signed in: yes" in " ".join((r.stdout or "").split()),
                         f"Telegram accepts the session of account '{label}'", f"./install module login telegram {label}")
        if built:       # the pipeline's own account of what a run would do; it asks Telegram about the session
            r = stack("run", "--rm", "-T", "telegram-backup", "bash", "bin/daily.sh", "--check", "--online",
                      check=False, quiet=True, timeout=180)
            ok &= _check("signed in: yes" in " ".join((r.stdout or "").split()), "Telegram accepts the backup tool's session",
                         "./install module login telegram")
            plan = " | ".join(" ".join(l.split()) for l in (r.stdout or "").splitlines() if l.startswith(("media:", "notes go to:")))
            ok &= _check(r.returncode == 0 and "NOT" not in plan, f"the pipeline accepts the settings ({plan or 'no answer'})",
                         "./install (it writes the media settings), then ./install doctor media")
    elif name in ("gmail", "calendar"):
        ok &= _check(running("google-actions"), "google-actions service is running", "scripts/stack logs google-actions")
        labels = [p.split("=")[0].strip() for p in csv(settings.get("GMAIL_ACCOUNTS", ""))]
        ok &= _check(bool(labels), "GMAIL_ACCOUNTS lists at least one account", "./install module login " + name)
        for label in labels:
            ok &= _check(f"GOOGLE_REFRESH_TOKEN_{label.upper()}" in have, f"account '{label}' is linked",
                         f"./install module login {name} --account {label}")
        if labels and ok:
            r = run([sys.executable, os.path.join(ROOT, "scripts", "check-google-tokens.py")], check=False, quiet=True)
            ok &= _check(r.returncode == 0, "Google accepts the stored tokens", "re-link the account")
    elif name == "whatsapp":
        wa, email = settings.get("WHATSAPP_DATA_DIR", ""), settings.get("WHATSAPP_BACKUP_EMAIL", "")
        ok &= _check(bool(email), "WHATSAPP_BACKUP_EMAIL names the Google account of the backup", "./install module add whatsapp")
        ok &= _check(bool(re.fullmatch(r"\d{7,15}( \d{7,15})*", settings.get("WHATSAPP_NUMBERS", ""))),
                     "WHATSAPP_NUMBERS lists the phone number(s), digits only", "./install module add whatsapp")
        keys = read_file(os.path.join(state_dir, "secrets", "whatsapp.env"))
        ok &= _check(all(re.fullmatch(r"[A-Z0-9_]+=[0-9a-fA-F\s]{64,}", l) for l in keys.splitlines()) and bool(keys.strip()),
                     "the 64-character key reached the importer's own secrets file and looks like one",
                     "./install secret WHATSAPP_DECRYPTION_KEY  (64 hexadecimal digits; a password-protected backup cannot be read)")
        ok &= _check(os.path.islink(os.path.join(ROOT, "whatsapp-importer", "data")) and os.path.isdir(wa),
                     "the importer's data directory exists", "./install")
        ok &= _check(bool(email) and os.path.exists(os.path.join(wa, "tokens", f"{email}_master.txt")),
                     "the importer is signed in to that Google account", "./install module login whatsapp")
        names = {l.split("=", 1)[0] for l in keys.splitlines() if "=" in l}
        for n in settings.get("WHATSAPP_NUMBERS", "").split()[1:]:     # the other numbers: their own key and account
            ok &= _check(f"WHATSAPP_DECRYPTION_KEY_{n}" in names, f"+{n} has its own 64-character key",
                         f"./install secret WHATSAPP_DECRYPTION_KEY_{n}")
            acct = whatsapp_email(settings, n)
            ok &= _check(os.path.exists(os.path.join(wa, "tokens", f"{acct}_master.txt")),
                         f"+{n}: the importer is signed in to its Google account",
                         f"./install module login whatsapp --number {n}")
        ok &= _check(own_image_here("whatsapp-importer"), "importer image is here",
                     f"scripts/stack {'pull' if settings.get('IMAGE_SOURCE', 'build') == 'pull' else 'build'} whatsapp-importer")
    elif name == "meetings":
        image = settings.get("MEETING_SYNC_IMAGE", "")
        if image:   # an image of the owner's own instead of the one built from Suslik's meetings/server
            ok &= _check(bool(out_of(["docker", "image", "ls", "-q", image])), f"image {image} exists", "docs/modules/meetings.md")
        else:
            server = meetings_server_dir(settings)
            ok &= _check(os.path.isfile(os.path.join(server, "Dockerfile")),
                         f"Suslik's meetings server is here ({server})",
                         "MEETINGS_SERVER_DIR must name a meetings/server directory; unset, it is "
                         "suslik/meetings/server of this checkout (docs/modules/meetings.md)")
            ok &= _check(own_image_here("meeting-sync"), "meeting-sync image is here",
                         f"scripts/stack {'pull' if settings.get('IMAGE_SOURCE', 'build') == 'pull' else 'build'} meeting-sync")
        ok &= _check(running("meeting-sync"), "meeting-sync is running", "scripts/stack logs meeting-sync")
    elif name == "backup":
        remote, base = settings.get("BACKUP_REMOTE", ""), os.path.join(data, "backups")
        problem = backup_target(remote, data)
        ok &= _check(not problem, "BACKUP_REMOTE names where backups go" + (f": {problem}" if problem else ""),
                     "docs/modules/backup.md")
        _check(not remote.startswith("/"), "backups leave this machine",
               "the repository is a directory on this machine's own disk: it protects against a mistake, "
               "not against losing the disk. ./install module login backup", advice=True)
        ok &= _check(os.path.exists(os.path.join(base, "config", "restic-password")),
                     "the repository password file exists", "./install module add backup")
        ok &= _check(own_image_here("backup"), "backup tools image is here",
                     f"scripts/stack {'pull' if settings.get('IMAGE_SOURCE', 'build') == 'pull' else 'build'} backup")
        r = run([sys.executable, os.path.join(ROOT, "scripts", "backup.py"), "restic", "cat", "config"], check=False, quiet=True)
        ok &= _check(r.returncode == 0, "the repository answers and the password opens it",
                     "./install module add backup (creates it); for a remote: ./install module login backup first")
        for line_ok, text, fix, advice in backup_report(read_status(data, "backup-status.json"), time.time()):
            _check(line_ok, text, fix, advice=advice)
            ok &= line_ok or advice
    elif name == "circles":      # each reader of the signed logs: one that waits lets no answer out, so it is said here
        r = stack("exec", "-T", "desk-core", "python3", "/app/core_readers.py", check=False, quiet=True)
        ok &= _check(r.returncode == 0, "every part that checks your signatures follows them: "
                     + ("; ".join(r.stdout.split("\n")).strip("; ") or "desk-core does not answer"),
                     "docs/modules/circles.md, \"When nothing goes out\"")
        # and when each scheduled job last succeeded (frontdesk/job_status.py): one that stopped leaves only its age
        r = run([sys.executable, os.path.join(ROOT, "frontdesk", "job_status.py"), "show",
                 os.path.join(settings.get("DATA_DIR", ""), "circles")], check=False, quiet=True)
        ok &= _check(r.returncode == 0, "the scheduled jobs do their work: "
                     + ("; ".join((r.stdout or "").split("\n")).strip("; ") or "their state cannot be read"),
                     "docs/modules/circles.md, \"When nothing goes out\"")
    elif name == "tailnet":
        ok &= _check(running("ts-openclaw"), "tailscale sidecar is running", "scripts/stack logs ts-openclaw")
    elif name == "logins":       # the selected password manager's own checks, one line each
        r = run([sys.executable, os.path.join(ROOT, "scripts", "logins"), "doctor"], check=False)
        ok &= _check(r.returncode == 0, "the password manager is installed, signed in and its vault readable",
                     "scripts/logins doctor; docs/modules/logins.md")
    elif name in ("people", "proactive"):
        ok &= _check(os.path.isdir(os.path.join(openclaw_home(settings), "people-registry")), "people registry directory exists",
                     "scripts/stack-init.py")
    if not (name == "circles" and experimental_circles(settings)):
        ok &= doctor_jobs(name, settings)
    return ok


def rclone_sections(text: str) -> dict[str, dict[str, str]]:
    """The sections of an rclone.conf: name -> {key: value}."""
    out: dict[str, dict[str, str]] = {}
    current = None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if m := re.fullmatch(r"\[([^\]]+)\]", line):
            current = out.setdefault(m.group(1).strip(), {})
        elif current is not None and "=" in line:
            k, v = line.split("=", 1)
            current[k.strip()] = v.strip()
    return out


def media_store_local(conf_text: str, remote: str) -> bool:
    """Does the media remote (MEDIA_REMOTE, `mediacrypt:`) keep its files on this server's disk? Followed through the
    wrapping remotes (crypt, alias, …: their `remote = `) to a plain path or a `type = local` remote. Anything else, an
    S3 bucket or a Storage Box, is reached over the network; a remote the file does not name counts as one."""
    sections, seen = rclone_sections(conf_text), set()
    target = remote
    while True:
        name, sep, rest = target.partition(":")
        if not sep or os.path.isabs(target):
            return True                         # a plain path: a directory here
        if not name:                            # an on-the-fly remote, `:local:/srv/x` or `:s3:bucket`
            return rest.startswith("local:")
        if name in seen or name not in sections:
            return False
        seen.add(name)
        sec = sections[name]
        if sec.get("type") == "local":
            return True
        if "remote" not in sec:
            return False                        # s3, sftp, drive, …: a store over the network
        target = sec["remote"]


def media_roundtrip(settings: dict[str, str], runner=subprocess.run) -> bool:
    """Write a random file into the encrypted store and read it back (the restore test). A store on this server's
    disk is tested with no network at all, and must not hold the file in plain; one in a bucket (an online remote)
    can only be reached over the network, so its test has it (as the media proxy does)."""
    import hashlib
    import secrets as pysecrets
    conf = os.path.join(settings.get("DATA_DIR", ""), "media", "config")
    store = os.path.join(settings.get("DATA_DIR", ""), "media", "store")
    payload = pysecrets.token_bytes(4096)
    remote = settings.get("MEDIA_REMOTE", "mediacrypt:")
    local = media_store_local(read_file(os.path.join(conf, "rclone.conf")) or "", remote)
    name = f"doctor-{pysecrets.token_hex(6)}.bin"
    base = ["docker", "run", "--rm", "-i", *(["--network", "none"] if local else []),
            "--user", f"{CONTAINER_UID}:{CONTAINER_UID}",
            "-v", f"{conf}:/config:ro", "-v", f"{store}:{store}", pins.dockerfile_stage("media-proxy/Dockerfile", "rclone"), "--config", "/config/rclone.conf"]
    try:
        put = runner(base + ["rcat", f"{remote}_doctor/{name}"], input=payload, capture_output=True, timeout=120)
        got = runner(base + ["cat", f"{remote}_doctor/{name}"], capture_output=True, timeout=120)
        runner(base + ["purge", f"{remote}_doctor"], capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False
    stored_plain = local and os.path.isdir(store) and any(payload in open(os.path.join(dp, f), "rb").read()
                                                          for dp, _, fs in os.walk(store) for f in fs)
    return put.returncode == 0 and hashlib.sha256(got.stdout).digest() == hashlib.sha256(payload).digest() \
        and not stored_plain


def experimental_circles(settings: dict[str, str]) -> bool:
    """An experimental instance whose settings switch the front desk on: there it is a profile, not a module, and cron
    starts its jobs, not the scheduler (docs/CHANNELS.md)."""
    return bool(settings.get("EXPERIMENTAL_OF_DATA_DIR")) \
        and "experimental-circles" in csv(settings.get("COMPOSE_PROFILES", "").replace(" ", ","))


def cmd_doctor(args: list[str]) -> int:
    refuse_legacy()
    settings, states = settings_now(), service_states()
    enabled = csv(settings.get("MODULES", ""))
    if experimental_circles(settings):
        enabled.append("circles")
    names = args[:1] if args else ["core"] + enabled
    ok = True
    for name in names:
        say(f"{name}")
        if name == "core":
            ok &= doctor_core(settings, states)
        elif name in MODULES:
            if name not in enabled:
                say(f"  (not switched on: ./install module add {name})")
                continue
            ok &= doctor_module(name, settings, states)
        else:
            raise Stop(f"unknown module {name!r}")
    say("\nNo failures." if ok else "\nSome checks failed; each line above says what to do.")
    return 0 if ok else 1


# ============================================================================ secrets, auth

def cmd_secret(args: list[str]) -> int:
    refuse_legacy()
    if not args or not re.fullmatch(r"[A-Z][A-Z0-9_]*", args[0]):
        raise Stop("usage: ./install secret KEY     (the value is asked for, hidden)")
    value = sys.stdin.readline().rstrip("\n") if not sys.stdin.isatty() else getpass.getpass(f"{args[0]}: ")
    if not value:
        raise Stop("empty value; nothing changed")
    if settings_now().get("EXPERIMENTAL_OF_DATA_DIR") and args[0] in FRONT_DESK_SECRETS:
        return front_desk_secret(args[0], value, "--no-start" not in args)
    set_secrets({args[0]: value})
    say(f"{args[0]} stored in secrets.env.")
    graph_changed = update_graph_state()
    if "--no-start" not in args:
        run(["bash", os.path.join(ROOT, "scripts", "sync-secrets.sh")], check=False)
        if graph_changed and "suslik" in csv(settings_now().get("MODULES", "")):
            # SUSLIK_GRAPH_STATE is the gateway's environment: recreate it so /graphs and its notice follow
            stack("up", "-d", "--no-deps", "suslik-gateway", quiet=True, check=False)
    return 0


# The front desk's own keys, each read by its own scope's file alone (stack-init.py SCOPES; the circles design §13
# "Secrets"). On an experimental instance (docs/CHANNELS.md) secrets.env is not the way: there is no assistant and no
# model key of its own, so sync-secrets.sh stops before any file is written, and stack-init's --secrets would write
# every scope's file again from secrets.env alone, emptying the ones set by hand (graph.env, contour labelling's key).
FRONT_DESK_SECRETS = {"DESK_LLM_API_KEY": "desk-llm"}


def front_desk_secret(key: str, value: str, start: bool) -> int:
    """An experimental instance: `key` into its scope's file only (STATE_DIR/secrets/<scope>.env, mode 600, other
    lines kept), never secrets.env; then the front desk again (experimental.py front-desk), which recreates the one
    service that reads it, where the front desk is on. Its exit status is this command's."""
    if "\n" in value or "\r" in value:
        raise Stop(f"{key}: a secret cannot contain a line break")
    settings = settings_now()
    path = os.path.join(settings.get("STATE_DIR") or os.path.join(ROOT, "state"), "secrets", f"{FRONT_DESK_SECRETS[key]}.env")
    write_file(path, merge_env(read_file(path), {key: value}, quote=lambda v: v), 0o600)
    say(f"{key} stored in {path} (this experimental instance's front desk reads it from there; secrets.env is not used).")
    if not start:
        return 0
    if "experimental-circles" not in settings.get("COMPOSE_PROFILES", "").replace(",", " ").split():
        say("  the front desk is off here; it reads the key when it starts.")
        return 0
    return run([sys.executable, os.path.join(ROOT, "scripts", "experimental.py"), "front-desk"], check=False).returncode


def update_graph_state() -> bool:
    """Recompute GRAPH_STATE after a secret changed (./install computes it otherwise); True if it changed.
    An install from before GRAPH_STATE existed has none and keeps compose's default (on)."""
    current = settings_now()
    if "GRAPH_STATE" not in current:
        return False
    state = graph_state(secret_names(), {**parse_env(read_file(EXAMPLE_ENV)), **current}, machine_facts()["ram_mb"])
    if state == current["GRAPH_STATE"]:
        return False
    set_settings({"GRAPH_STATE": state})
    say(f"  the knowledge graph is now {'on' if state == 'on' else 'off (' + state + ')'}.")
    return True


def cmd_auth(args: list[str]) -> int:
    refuse_legacy()
    settings = settings_now()
    action = args[0] if args else ""
    if action in ("local", "domain"):
        asker = Asker(None if sys.stdin.isatty() else {})
        updates = {"AUTH_MODE": action}
        if action == "domain":
            domain = (args[1] if len(args) > 1 else "") or asker.ask("DOMAIN", "Domain that points at this machine",
                                                                      settings.get("DOMAIN", ""))
            if not domain:
                raise Stop("a domain is needed: ./install auth domain bot.example.org")
            tls = settings.get("EDGE_TLS", "auto")
            updates.update({"DOMAIN": domain})
            if tls == "off":
                say("EDGE_TLS=off: another proxy terminates TLS; the auth proxy stays on 127.0.0.1.")
            else:
                updates.update({"EDGE_BIND": "0.0.0.0", "EDGE_HTTP_PORT": "80", "EDGE_HTTPS_PORT": "443"})
        else:
            updates.update({"EDGE_BIND": "127.0.0.1"})
            if settings.get("EDGE_HTTP_PORT") == "80":
                updates.update({"EDGE_HTTP_PORT": "8080", "EDGE_HTTPS_PORT": "8443"})
        enabled = with_requirements(csv(settings.get("MODULES", "")) + ["auth"])
        updates["MODULES"] = ",".join(enabled)
        clashes = port_clashes({**parse_env(read_file(EXAMPLE_ENV)), **settings, **updates})
        if clashes:
            raise Stop("nothing changed: " + "; ".join(clashes))
        set_settings(updates)
        if "--no-start" in args:
            return 0
        if action == "local":
            # the portal belongs to domain mode only; its profile is about to disappear
            run([os.path.join(ROOT, "scripts", "stack"), "--profile", "authelia", "rm", "-sf", "authelia"],
                check=False, quiet=True)
        apply(settings_now(), build=False)
        stack("up", "-d", "--force-recreate", "--no-deps", "edge", "openclaw-gateway", quiet=True)
        bad = wait_healthy(300)
        say("  all services are running and healthy." if not bad else "  not healthy yet: " + ", ".join(bad))
        state = settings.get("STATE_DIR") or os.path.join(ROOT, "state")
        if action == "domain":
            say(f"\nPortal: https://{updates['DOMAIN']}/authelia  — first login in {state}/auth/initial-password-portal.txt\n"
                "Then enrol a second factor without e-mail: ./install auth totp")
        else:
            say(f"\nPanel: http://127.0.0.1:{settings_now().get('EDGE_HTTP_PORT', '8080')}"
                f"{settings.get('CONTROL_UI_PATH', '/secure/bot/admin')}/  — the local login is the one from "
                f"{state}/auth/initial-password.txt")
        return 0
    if action == "totp":
        if settings.get("AUTH_MODE") != "domain":
            raise Stop("a second factor exists in domain mode only (./install auth domain)")
        project, user = settings.get("COMPOSE_PROJECT_NAME", "mybot"), settings.get("AUTH_USER", "admin")
        uri = None
        for _ in range(8):                  # a portal that has just started is still preparing its storage
            r = run(["docker", "exec", f"{project}-authelia-1", "authelia", "storage", "user", "totp", "generate",
                     user, "--force", "--config", "/config/configuration.yml"], check=False, quiet=True)
            uri = re.search(r"otpauth://\S+", r.stdout or "")
            if r.returncode == 0 and uri:
                break
            time.sleep(5)
        if r.returncode != 0 or not uri:
            raise Stop("the portal did not produce a TOTP secret; is it running? (scripts/stack logs authelia)")
        say("Add this to your authenticator app (it is shown once, here, and nowhere else):\n")
        say("  " + uri.group(0).rstrip("'\"."))
        if shutil.which("qrencode"):
            subprocess.run(["qrencode", "-t", "ANSIUTF8", uri.group(0).rstrip("'\".")], check=False)
        else:
            say("\n  (install `qrencode` to get a QR code here; otherwise type the secret= part into the app)")
        say("\nThe next login at the portal asks for the code.")
        return 0
    raise Stop("usage: ./install auth local | domain [DOMAIN] | totp")


# Settings `./install set` leaves to the command that also builds or adds what they change.
SET_ELSEWHERE = {
    "MODULES": "./install module add|remove NAME", "AUTH_MODE": "./install auth local|domain",
    "STACK_LAYOUT": "the layout is chosen once, at the first install",
    **{k: "they decide which images are built: ./install"
       for k in ("OPENCLAW_IMAGE", "OPENCLAW_BASE_IMAGE", "GATEWAY_BROWSER", "MEETING_SYNC_IMAGE", "MEETINGS_SERVER",
                 "SUSLIK_PUBLIC_NAME", "GRAPH_STATE", "LIVESYNC_BRIDGE_REPO", "LIVESYNC_BRIDGE_REF", "IMAGE_SOURCE",
                 "IMAGE_REGISTRY", "IMAGE_NAMESPACE", "IMAGE_TAG")},
}
CONFIG_MOUNT = "/opt/mybot/config"
SOURCE_SUFFIXES = (".py", ".sh", ".js", ".mjs", ".ts", ".toml", ".json", ".yml", ".yaml", ".env")


def parse_set_args(args: list[str], example: dict[str, str]) -> dict[str, str]:
    """KEY=VALUE arguments, each a setting of config/instance.example.env that `set` may change."""
    if not args:
        raise Stop("usage: ./install set KEY=VALUE [KEY=VALUE...]")
    values: dict[str, str] = {}
    for arg in args:
        key, eq, value = arg.partition("=")
        if not eq or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise Stop(f"not KEY=VALUE: {arg[:40]!r}")
        if is_secret(key):
            raise Stop(f"{key} is a secret: ./install secret {key} (it is typed hidden, never on the command line)")
        if key in SET_ELSEWHERE:
            raise Stop(f"{key} is not changed with `set`: {SET_ELSEWHERE[key]}")
        if key not in example:
            raise Stop(f"{key} is not a setting (config/instance.example.env lists them)")
        env_value(value)                                    # refuses what the file cannot hold
        values[key] = value
    return values


def compose_services_json() -> dict:
    r = subprocess.run([os.path.join(ROOT, "scripts", "stack"), "config", "--format", "json"], cwd=ROOT,
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise Stop("scripts/stack config failed:\n" + "\n".join((r.stderr or "").splitlines()[-5:]))
    return json.loads(r.stdout).get("services") or {}


def mentions(directory: str, keys: set[str]) -> bool:
    """Does any source file under `directory` name one of `keys`? (A service that reads config/instance.env itself.)"""
    words = re.compile(r"\b(" + "|".join(map(re.escape, sorted(keys))) + r")\b")
    for top, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__", ".venv", "venv")]
        for name in files:
            if not name.endswith(SOURCE_SUFFIXES):
                continue
            path = os.path.join(top, name)
            try:
                if os.path.getsize(path) > 2_000_000:
                    continue
                with open(path, encoding="utf-8", errors="ignore") as f:
                    if words.search(f.read()):
                        return True
            except OSError:
                continue
    return False


def services_reading(before: dict, after: dict, keys: set[str]) -> tuple[list[str], list[str]]:
    """(services whose compose settings changed: recreate them, services that read config/instance.env themselves and
    name one of the keys in their source: restart them). From `scripts/stack config` before and after the change."""
    recreate = sorted(n for n in after if n in before and after[n] != before[n])
    restart = []
    for name, svc in sorted(after.items()):
        if name in recreate:
            continue
        if CONFIG_MOUNT not in {v.get("target") for v in svc.get("volumes") or [] if isinstance(v, dict)}:
            continue
        context = (svc.get("build") or {}).get("context") or ""
        if context and os.path.isdir(context) and mentions(context, keys):
            restart.append(name)
    return recreate, restart


def cmd_set(args: list[str]) -> int:
    """`./install set KEY=VALUE...`: change settings, back up config/instance.env first, restart only what reads them.
    Never builds an image."""
    refuse_legacy()
    if not os.path.exists(INSTANCE_ENV):
        raise Stop("this checkout is not installed yet: ./install")
    example = parse_env(read_file(EXAMPLE_ENV))
    values = parse_set_args(args, example)
    current = settings_now()
    values = {k: v for k, v in values.items() if current.get(k) != v}
    if not values:
        say("Nothing to change: every value is already in force.")
        return 0
    problems = validate_settings({**example, **current, **values})
    if problems:
        raise Stop("not changed:\n  - " + "\n  - ".join(problems))
    before = compose_services_json()
    backup = f"{INSTANCE_ENV}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(INSTANCE_ENV, backup)
    os.chmod(backup, os.stat(INSTANCE_ENV).st_mode & 0o777)
    set_settings(values)
    say(f"Set {', '.join(sorted(values))} in config/instance.env (the file before: {os.path.basename(backup)}).")
    try:
        after = compose_services_json()
    except Stop:
        shutil.copy2(backup, INSTANCE_ENV)
        raise Stop("the stack's configuration does not load with that value; config/instance.env was put back") from None
    recreate, restart = services_reading(before, after, set(values))
    running = {n for n, (state, _) in service_states().items() if state == "running"}
    recreate = [n for n in recreate if n in running]
    restart = [n for n in restart if n in running]
    if recreate:
        say("Recreating " + ", ".join(recreate) + "...")
        stack("up", "-d", "--no-deps", "--no-build", *recreate, quiet=True, timeout=900)
    if restart:
        say("Restarting " + ", ".join(restart) + "...")
        stack("restart", *restart, quiet=True, timeout=900)
    circles = "CIRCLES_ENROL" in values and bool(current.get("EXPERIMENTAL_OF_DATA_DIR"))
    if circles:
        app_path_follows(settings_now())
    if not recreate and not restart and not circles:
        say("No running service reads it at start; jobs read it on their next run.")
    return 0


def cmd_status(_args: list[str]) -> int:
    refuse_legacy()
    settings = settings_now()
    for name, (state, health) in sorted(service_states().items()):
        say(f"  {name:<20} {state}{' / ' + health if health else ''}")
    say(f"modules: {settings.get('MODULES') or '(core only)'}")
    if "auth" in csv(settings.get("MODULES", "")):
        say("panel: " + (f"https://{settings.get('DOMAIN')}" if settings.get("AUTH_MODE") == "domain"
                         else f"http://127.0.0.1:{settings.get('EDGE_HTTP_PORT', '8080')}")
            + settings.get("CONTROL_UI_PATH", "/secure/bot/admin") + "/")
    return 0


COMMANDS = {"set": cmd_set, "check": cmd_check, "telegram-id": cmd_telegram_id, "module": cmd_module, "doctor": cmd_doctor,
            "secret": cmd_secret, "auth": cmd_auth, "status": cmd_status}


def main(argv: list[str]) -> int:
    try:
        if argv and argv[0] in ("-h", "--help", "help"):
            say(__doc__)
            return 0
        if argv and argv[0] in COMMANDS:
            return COMMANDS[argv[0]](argv[1:])
        if argv and not argv[0].startswith("--"):
            raise Stop(f"unknown command {argv[0]!r}; ./install --help")
        return cmd_install(argv)
    except Stop as e:
        say(f"\ninstall: {e}")
        return 2
    except (KeyboardInterrupt, EOFError):
        say("\ninstall: stopped; nothing half-written (run it again to continue)")
        return 130


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
