#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Prepare an installation made from stack/compose.yml: directories, generated secrets and
the rendered config of the auth proxy, the login portal, CouchDB and the gateway.

    stack-init.py            create what is missing; never overwrites a secret or a password
    stack-init.py --secrets  only rewrite the per-service secret files from secrets.env + .env;
                             prints `restart: SERVICE ...` for the services whose file changed
    stack-init.py --circles-dirs  only make DATA_DIR/circles' missing directories (make_circles_dirs): a ship to an
                             experimental instance runs it, as a release may mount one that is not there yet
    stack-init.py --front-desk  only the front desk's directories, keys and bearers (module circles), each made once
                             and kept; says why and exits 1 where the front desk may not run

Safe to re-run: templates are re-rendered, generated values are kept. Nothing secret is
printed; first-login passwords go to STATE_DIR/auth/initial-password.txt (local mode) and
initial-password-portal.txt (domain mode), both mode 600.
Refuses to run unless STACK_LAYOUT=hardened, so it cannot touch a host on the legacy layout.

What goes where (STATE_DIR defaults to <checkout>/state):
    .env                              bootstrap passwords compose interpolates (the graph, CouchDB, ...)
    STATE_DIR/secrets/<scope>.env     the subset of secrets.env one service may see (SCOPES and the descriptions' skills)
    STATE_DIR/secrets/ext-<id>/<KEY>  one file per key of an extension with runs or a service (mode 600), which its
                                      compose fragment mounts as a secret (never its environment, D11)
    STATE_DIR/extensions.compose.yml  not written here: the connectors' registry lists the compose fragments of the
                                      service extensions that are on in it, which scripts/stack includes
    STATE_DIR/secrets/connector-vault.key  the key sealing connector secrets (scripts/connector_vault.py), made once
    STATE_DIR/auth/Caddyfile          from stack/auth/Caddyfile.<AUTH_MODE>.tmpl
    STATE_DIR/auth/authelia/          configuration.yml, users_database.yml, secrets/, data/
    STATE_DIR/sync/livesync.ini       from stack/sync/livesync.ini.tmpl
    DATA_DIR/media/config/            hmac.secret, rclone.conf (crypt over DATA_DIR/media/store), KEY-BACKUP.txt,
                                      media.env (MEDIA_S3_ENV: where the importers put media and how notes link to it)
    OPENCLAW_CONFIG_DIR/openclaw.json from scripts/render-openclaw.py (only when absent)
"""
from __future__ import annotations

import ast
import contextlib
import os
import re
import secrets as pysecrets
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
sys.path.insert(1, os.path.join(ROOT, "scripts"))
import instance_settings as settings  # noqa: E402

import connectors_registry  # noqa: E402
import extension_gen  # noqa: E402
import pins  # noqa: E402
import server_proof  # noqa: E402
from connector_vault import fsync_dir  # noqa: E402

# The helpers below run the same pinned images the stack runs (stack/compose.yml, scripts/pins.py).
CADDY_IMAGE = pins.compose_image("edge")
AUTHELIA_IMAGE = pins.compose_image("authelia")
RCLONE_IMAGE = pins.dockerfile_stage("media-proxy/Dockerfile", "rclone")

# Which secrets each service receives. A key that is not listed for a service never reaches
# it; the scheduler is the only place that reads secrets.env whole (docs/PACKAGING.md §7).
# Only the keys no description declares: a skill's keys come from its description (skill.scope),
# an extension's own from its `keys` (ext-<id>); scopes() merges them (extension_gen.scopes).
SCOPES: dict[str, list[str]] = {
    "gateway": ["ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "OPENAI_API_KEY", "ELEVENLABS_API_KEY",
                "OPENROUTER_API_KEY", "BOT_LLM_API_KEY", "OPENCLAW_GATEWAY_PASSWORD"],

    "graph": ["OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY"],
    "graph-ui": ["ANTHROPIC_API_KEY"],
    "meetings": ["ANTHROPIC_API_KEY", "ELEVENLABS_API_KEY", "TELEGRAM_BOT_TOKEN", "UPLOAD_TOKEN"],
    "google": [],               # every key matching GOOGLE_KEYS: the google-actions sidecar
    "selfadmin": ["TELEGRAM_BOT_TOKEN"],     # to send the owner approval requests itself
    "whatsapp": [],             # every key matching WHATSAPP_KEYS: the run-on-demand importer
    "telegram": ["TG_API_ID", "TG_API_HASH"],   # the backup's own Telegram application
    # circles: the front desk's own model key, read by desk-llm-proxy alone (the circles design, §13 "Secrets")
    "desk-llm": ["DESK_LLM_API_KEY"],
}
# The services that read each file; `stack-init.py --secrets` names the ones to recreate.
SCOPE_SERVICES = {"gateway": ["openclaw-gateway"], "graph": ["graphiti-mcp"], "graph-ui": ["graph-ui"],
                  "meetings": ["meeting-sync"], "google": ["google-actions"], "selfadmin": ["selfadmin"],
                  "whatsapp": [], "telegram": [],          # started per run; nothing to recreate
                  "desk-llm": ["desk-llm-proxy"]}
# The Google credentials go to the google-actions sidecar. GATEWAY_GOOGLE_ACTIONS=on (the
# first host) also hands them to the gateway, where a prompt-injected assistant with shell
# access could read them; off by default.
GOOGLE_KEYS = re.compile(r"^(GOOGLE_OAUTH_CLIENT_ID|GOOGLE_OAUTH_CLIENT_SECRET|GOOGLE_REFRESH_TOKEN_[A-Z0-9_]+)$")
# the app's gate for Drive per account (Settings ▸ Connections ▸ Google Drive)
GOOGLE_DRIVE_GATE = re.compile(r"^GOOGLE_DRIVE_READ_[A-Z0-9_]+$")
# The 64-character keys of the WhatsApp backups (one shared, or one per phone number). They decrypt
# the owner's whole WhatsApp history and go to the importer's container only.
WHATSAPP_KEYS = re.compile(r"^WHATSAPP_DECRYPTION_KEY(_[0-9]+)?$")
# Generated once into .env when missing.
BOOTSTRAP = {"NEO4J_USER": "neo4j", "NEO4J_PASSWORD": None, "GRAPHITI_GROUP_ID": "main",
             "OPENCLAW_GATEWAY_PASSWORD": None, "COUCHDB_USER": "admin", "COUCHDB_PASSWORD": None,
             "LIVESYNC_DB": "obsidian", "LIVESYNC_PASSPHRASE": None}
# The Suslik server's own keys: one file each in DATA_DIR/suslik/keys (it reads them as files, so they never
# sit in its environment). secrets.env name -> file name.
GATEWAY_KEYS = {"ANTHROPIC_API_KEY": "anthropic.key", "OPENAI_API_KEY": "openai.key",
                "TELEGRAM_BOT_TOKEN": "telegram-bot.token", "UPLOAD_TOKEN": "meetings.token",
                "ELEVENLABS_API_KEY": "elevenlabs.key"}     # read aloud (suslik/src/config.js tts)
KEY_LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")


# ----------------------------------------------------------------------------- pure pieces

def render_template(text: str, values: dict[str, str], modules: set[str]) -> str:
    """{{KEY}} substitution plus line blocks:  #if module:NAME | #if KEY=value ... #endif."""
    out, stack = [], []
    for line in text.splitlines():
        m = re.fullmatch(r"\s*#if\s+(\S+)\s*", line)
        if m:
            cond = m.group(1)
            if cond.startswith("module:"):
                ok = cond[7:] in modules
            elif "=" in cond:
                k, v = cond.split("=", 1)
                ok = values.get(k, "") == v
            else:
                raise ValueError(f"bad condition: {line.strip()}")
            stack.append(ok)
            continue
        if re.fullmatch(r"\s*#endif\s*", line):
            if not stack:
                raise ValueError("#endif without #if")
            stack.pop()
            continue
        if all(stack):
            out.append(line)
    if stack:
        raise ValueError("#if without #endif")
    text = "\n".join(out) + "\n"

    def sub(m: re.Match) -> str:
        if m.group(1) not in values:
            raise KeyError(f"template needs {m.group(1)}")
        return values[m.group(1)]
    return re.sub(r"\{\{([A-Z][A-Z0-9_]*)\}\}", sub, text)


# The asker host as desk-gate takes it (frontdesk/gate.py asker_host_problem): a bare lowercase DNS name of two labels or
# more, at most 253 characters, its last label starting with a letter, so never an IP literal in any spelling (a
# passkey's RP ID cannot be one). The edge is built only for a host the gate will serve.
ASKER_HOST_RE = re.compile(r"(?=.{1,253}\Z)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*"
                           r"\.[a-z]([a-z0-9-]{0,61}[a-z0-9])?")


def public_caddyfile(values: dict[str, str], modules: frozenset = frozenset()) -> str:
    """The public name's proxy config. PUBLIC_EDGE_MODE: full (the Suslik server and /setup/*) or
    setup (only /setup/*; the rest answers 503). SUSLIK_TLS=external: plain HTTP behind a TLS
    terminator, no certificate requests, and no second name.

    `modules` (passed by this script only; scripts/setup_boot.py's setup-mode proxy passes none): with `circles` on and
    ASKER_PUBLIC_NAME set, a second site, the asker host (the circles design, §13), with no fallback name. With
    `federation` on, /federation/v1/* goes to federation, under FEDERATION_PUBLIC_NAME when the instance has one (a
    site of its own), else on the main name before the catch-all (docs/CIRCLES.md §13)."""
    name, fallback = values["SUSLIK_PUBLIC_NAME"], values.get("SUSLIK_FALLBACK_NAME", "")
    mode = values.get("PUBLIC_EDGE_MODE") or "full"
    if mode not in ("full", "setup"):
        raise ValueError(f"PUBLIC_EDGE_MODE must be full or setup (got {mode!r})")
    if values.get("SUSLIK_TLS") == "external":
        sites = f"http://{name}"
    else:
        sites = f"{name}, {fallback}" if fallback else name
    asker = (values.get("ASKER_PUBLIC_NAME") or "").strip()      # as desk-gate reads it: nothing normalised
    on = set()
    if "circles" in modules and asker and mode == "full":
        if not ASKER_HOST_RE.fullmatch(asker) or asker == name.lower():
            raise ValueError(f"ASKER_PUBLIC_NAME must be a bare lowercase host name of its own (got {asker!r})")
        on.add("circles")
    fed, fed_name = "", values.get("FEDERATION_PUBLIC_NAME", "")
    if "federation" in modules and mode == "full":
        if fed_name and not re.fullmatch(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", fed_name):
            raise ValueError(f"FEDERATION_PUBLIC_NAME is not a host name (got {fed_name!r})")
        if "circles" in on and fed_name == asker:       # two sites of one name: Caddy would not start at all
            raise ValueError(f"FEDERATION_PUBLIC_NAME and ASKER_PUBLIC_NAME must be different names (both {asker!r})")
        # the main name (or its fallback) as the federation name too: the path on the main site, never a second
        # block for the same name
        fed = "site" if fed_name and fed_name not in (name.lower(), fallback.lower()) else "path"
    fed_site = (f"http://{fed_name}" if values.get("SUSLIK_TLS") == "external" else fed_name) if fed == "site" else ""
    net = values.get("STACK_NET", "") or "10.213.7"
    with open(os.path.join(ROOT, "stack", "public", "Caddyfile.tmpl"), encoding="utf-8") as f:
        return render_template(f.read(), {"SITE_ADDRESSES": sites, "PUBLIC_EDGE_MODE": mode,
                                          "SUSLIK_TLS": values.get("SUSLIK_TLS", ""),
                                          "EDGE_UPSTREAM": edge_upstream(values.get("STACK_NET", "")),
                                          "ASKER_SITE": f"http://{asker}" if values.get("SUSLIK_TLS") == "external"
                                          else asker, "DESK_GATE": "desk-gate:8790",
                                          "FEDERATION": fed, "FEDERATION_SITE": fed_site,
                                          # federation's public listener: its pinned address on desk-public
                                          "FED_UPSTREAM": f"{net}.237:8460"}, on)


def edge_upstream(stack_net: str) -> str:
    """The one address a TLS terminator on this host reaches the public edge from: Docker's port forward
    enters the `public` network (stack/compose.yml, STACK_NET.112/29) from that network's gateway, which
    Docker gives the subnet's first host address."""
    net = stack_net or "10.213.7"
    parts = net.split(".")
    if len(parts) != 3 or not all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
        raise ValueError(f"STACK_NET must be three numbers like 10.213.7 (got {stack_net!r})")
    return f"{net}.113/32"


def read_env_lines(path: str) -> dict[str, str]:
    """KEY -> the whole original line (values are passed through untouched, never parsed)."""
    out: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f.read().split("\n"):
                m = KEY_LINE.match(line)
                if m:
                    out[m.group(1)] = line
    except FileNotFoundError:
        pass
    return out


def env_values(root: str = ROOT) -> dict[str, str]:
    """KEY -> value of .env and secrets.env (secrets.env wins): the values, not read_env_lines' whole lines."""
    lines = {**read_env_lines(os.path.join(root, ".env")), **read_env_lines(os.path.join(root, "secrets.env"))}
    out = {}
    for k, line in lines.items():
        value = line.split("=", 1)[1].strip()
        out[k] = value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value
    return out


def _catalogue(cat=None):
    """The checkout's descriptions (the catalog's and the platform's; nobody's own: those get no secret here)."""
    return cat if cat is not None else connectors_registry.catalogue(connectors_registry.Roots())


def scopes(cat=None, reply_provider: str = "") -> dict[str, list[str]]:
    """{scope: keys}: SCOPES with the keys the descriptions declare (extension_gen.scopes) after each scope's own, then
    the ext-<id> scopes. A description's scope that no service reads (not in SCOPES, not ext-) is left out."""
    out = {scope: list(keys) for scope, keys in SCOPES.items()}
    # Only the operator can opt in to interpreting owner replies in the host worker.
    key = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}.get(reply_provider)
    if key:
        out["selfadmin"].append(key)
    for scope, keys in extension_gen.scopes(_catalogue(cat)).items():
        if scope in out or scope.startswith(extension_gen.EXT_SCOPE):
            mine = out.setdefault(scope, [])
            mine += [k for k in keys if k not in mine]
    return out


def scope_services(cat=None) -> dict[str, list[str]]:
    """The services that read each scope: SCOPE_SERVICES, and an ext-<id> scope's service (none for runs only)."""
    cat = _catalogue(cat)
    out = {scope: list(svcs) for scope, svcs in SCOPE_SERVICES.items()}
    for scope in scopes(cat):
        if scope.startswith(extension_gen.EXT_SCOPE):
            d = cat.get(scope[len(extension_gen.EXT_SCOPE):]) or {}
            out[scope] = [d["service"]["name"]] if d.get("service") else []
    return out


def unknown_scopes(cat=None) -> list[str]:
    """`id: scope` for every skill whose scope no service reads (neither in SCOPES nor an ext- scope): its keys
    reach nothing, which stack-init.py says rather than leave silently."""
    return [f"{d['id']}: {d['skill']['scope']}" for d in _catalogue(cat).extensions
            if (d.get("skill") or {}).get("scope") and d["skill"]["scope"] not in SCOPES
            and not d["skill"]["scope"].startswith(extension_gen.EXT_SCOPE)]


def declared_in_scopes(cat=None, table=None) -> list[str]:
    """`scope: KEY` for every key SCOPES (or `table`, another checkout's) lists by hand that a description declares
    (it belongs to the description)."""
    declared = extension_gen.scopes(_catalogue(cat))
    return [f"{scope}: {k}" for scope, keys in (SCOPES if table is None else table).items() for k in keys
            if k in declared.get(scope, [])]


def scoped(lines: dict[str, str], scope: str, google_in_gateway: bool = False, table=None) -> list[str]:
    """The lines one service gets. Empty values are dropped. `table`: scopes() (the checkout's, by default)."""
    table = scopes() if table is None else table
    keep = [lines[k] for k in table[scope] if k in lines and lines[k].split("=", 1)[1]]
    if scope == "google" or (scope == "gateway" and google_in_gateway):
        keep += [line for k, line in sorted(lines.items()) if (GOOGLE_KEYS.match(k) or GOOGLE_DRIVE_GATE.match(k)) and line.split("=", 1)[1]]
    if scope == "whatsapp":
        keep += [line for k, line in sorted(lines.items()) if WHATSAPP_KEYS.match(k) and line.split("=", 1)[1]]
    return keep


def missing_bootstrap(existing: set[str], modules: set[str]) -> dict[str, str]:
    """Bootstrap keys to append to .env (generated where no fixed default exists)."""
    out = {}
    for key, default in BOOTSTRAP.items():
        if key in existing:
            continue
        if key.startswith(("COUCHDB_", "LIVESYNC_")) and "sync" not in modules:
            continue
        # Hex only: some of these end up on a command line inside a container (mgconsole's
        # --password in the graph's health check), where a leading "-" reads as an option.
        out[key] = default if default is not None else pysecrets.token_hex(24)
    return out


PUBLIC_IP_NAME = re.compile(r"(\d{1,3})[.-](\d{1,3})[.-](\d{1,3})[.-](\d{1,3})\.(?:sslip|nip)\.io$")


def egress_refuse(get, existing: set[str]) -> dict[str, str]:
    """`CX_EGRESS_REFUSE=<ip>/32` for .env when the public name is `<prefix>-<ip>.sslip.io` (or nip.io) and
    nothing sets the key yet: the connector sandbox's egress proxy (stack/cxegress/proxy.py) refuses the host's
    own public address, so an approved name cannot point back at this server's public edge. Empty (no entry)
    when the address cannot be told; the proxy then refuses only its built-in private ranges."""
    if "CX_EGRESS_REFUSE" in existing or get("CX_EGRESS_REFUSE"):
        return {}
    m = PUBLIC_IP_NAME.search((get("SUSLIK_PUBLIC_NAME") or "").lower())
    if not m or any(int(o) > 255 for o in m.groups()):
        return {}
    return {"CX_EGRESS_REFUSE": ".".join(str(int(o)) for o in m.groups()) + "/32"}


def site_values(get, modules: set[str]) -> dict[str, str]:
    """Template values that follow from the settings (no secrets)."""
    domain = get("DOMAIN")
    tls = get("EDGE_TLS", "auto")
    if tls not in ("auto", "internal", "off"):
        raise SystemExit("stack-init: EDGE_TLS must be auto, internal or off")
    def site(host: str) -> str:
        if tls == "off":
            return f"http://{host}:80"
        return host if tls == "auto" else f"{host}:443"
    sync_domain = get("SYNC_DOMAIN") or f"sync.{domain}"       # an empty value means "derive it"
    origins = f",https://{sync_domain}" if get("AUTH_MODE", "local") == "domain" else ""
    return {
        "DOMAIN": domain, "EDGE_TLS": tls,
        "SITE_ADDRESS": site(domain), "SYNC_SITE_ADDRESS": site(sync_domain),
        "MEETINGS_SITE_ADDRESS": site(get("MEETINGS_DOMAIN") or f"meetings.{domain}"),
        "CONTROL_UI_PATH": get("CONTROL_UI_PATH", "/secure/bot/admin"),
        "AUTH_USER": get("AUTH_USER", "admin"),
        "AUTH_POLICY": get("AUTH_POLICY", "two_factor"),
        "SYNC_ORIGINS": origins,
    }


# ----------------------------------------------------------------------------- I/O

def write_private(path: str, text: str, mode: int = 0o600) -> None:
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


def _value(line: str) -> str:
    """The value of one KEY=value line, as compose's env_file reads it (env_values' rule)."""
    value = line.split("=", 1)[1].strip()
    return value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value


def write_key_files(directory: str, values: dict[str, str]) -> bool:
    """An ext-<id> scope: one file per key (mode 600, the value as is, no newline) in a directory of mode 700; a key
    that has no value any more loses its file. Returns whether anything changed."""
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    if os.getuid() == 0:
        # as write_private: the directory (and so each file in it) belongs to the secrets directory's owner
        owner = os.stat(os.path.dirname(directory))
        os.chown(directory, owner.st_uid, owner.st_gid)
    changed = False
    for name in os.listdir(directory):
        if KEY_LINE.match(f"{name}=") and name not in values:
            os.unlink(os.path.join(directory, name))
            changed = True
    for key, value in values.items():
        path = os.path.join(directory, key)
        try:
            with open(path, encoding="utf-8") as f:
                if f.read() == value:
                    continue
        except FileNotFoundError:
            pass
        write_private(path, value)
        changed = True
    return changed


def rendered_keys(lines: dict[str, str], google_in_gateway: bool, cat=None, reply_provider: str = "") -> dict[str, list[str]]:
    """{scope: the keys it gets} for these secrets (names only): what write_secret_scopes writes."""
    table = scopes(cat, reply_provider)
    return {scope: [line.split("=", 1)[0] for line in scoped(lines, scope, google_in_gateway, table)] for scope in table}


# Keys a scope must hold while its module is on: without them its service does not start ("UPLOAD_TOKEN must be
# set"), so a file without one is never written; the old file stays and stack-init fails loudly.
REQUIRED_KEYS = {"meetings": ("meetings", ["UPLOAD_TOKEN"])}
# Generated keys the Suslik server also keeps as a file (GATEWAY_KEYS): when secrets.env has lost one, the file
# is the same secret (the recorder app holds it), so it is taken from there rather than dropped.
FROM_KEY_FILES = ("UPLOAD_TOKEN",)


class MissingKeys(RuntimeError):
    pass


def _key_file(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except (FileNotFoundError, IsADirectoryError):
        return ""


def only_new_google_token(before: dict, after: dict, label: str) -> bool:
    """A running gateway can let the built-in Google service pick up a new account.
    A rotation, revocation or unrelated change must still refresh the gateway environment."""
    if not re.fullmatch(r"[a-z0-9_]{1,40}", label):
        return False
    key = "GOOGLE_REFRESH_TOKEN_" + label.upper()
    gate = "GOOGLE_DRIVE_READ_" + label.upper()
    if not before or key in before or key not in after or not _value(after[key]):
        return False
    expected = {**before, key: after[key]}
    if gate not in before and gate in after and _value(after[gate]) == "on":
        expected[gate] = after[gate]
    return after == expected


def write_secret_scopes(state: str, google_in_gateway: bool, root: str = ROOT, cat=None,
                        modules: frozenset = frozenset(), keys_dir: str = "",
                        reply_provider: str = "") -> tuple[list[str], list[str]]:
    """Rewrite the per-service files (and the ext-<id> key directories). Returns (report lines, scopes whose content
    changed); an unchanged file is left alone, so its service is not recreated. A key secrets.env lacks but the
    Suslik server's key file (`keys_dir`, GATEWAY_KEYS) holds is taken from that file. A scope missing a key
    REQUIRED_KEYS names while its module is on is not rewritten: raises MissingKeys after the others are written."""
    lines = {**read_env_lines(os.path.join(root, ".env")),
             **read_env_lines(os.path.join(root, "secrets.env"))}
    if keys_dir:
        for name in FROM_KEY_FILES:
            if not (lines.get(name, "=").split("=", 1)[1].strip()):
                value = _key_file(os.path.join(keys_dir, GATEWAY_KEYS[name]))
                if value and "\n" not in value:
                    lines[name] = f"{name}={value}"
    table = scopes(cat, reply_provider if "selfadmin" in modules else "")
    report, changed, missing = [], [], []
    for scope in table:
        kept = scoped(lines, scope, google_in_gateway, table)
        module, required = REQUIRED_KEYS.get(scope, ("", []))
        lacking = [k for k in required if module in modules and not any(l.startswith(k + "=") for l in kept)]
        if lacking:
            missing.append(f"{scope}: {', '.join(lacking)}")
            report.append(f"{scope}: left as it was (no {', '.join(lacking)})")
            continue
        if scope.startswith(extension_gen.EXT_SCOPE):
            values = {line.split("=", 1)[0]: _value(line) for line in kept}
            if write_key_files(os.path.join(state, "secrets", scope), values):
                changed.append(scope)
            report.append(f"{scope}: {len(kept)} key(s)")
            continue
        text = "".join(l + "\n" for l in kept)
        path = os.path.join(state, "secrets", f"{scope}.env")
        try:
            with open(path, encoding="utf-8") as f:
                same = f.read() == text
        except FileNotFoundError:
            same = False
        if not same:
            write_private(path, text)
            changed.append(scope)
        report.append(f"{scope}: {len(kept)} key(s)")
    # an ext-<id> scope no description gives any more (the extension went, or lost its keys): its key files go
    secrets_dir = os.path.join(state, "secrets")
    for name in sorted(os.listdir(secrets_dir)) if os.path.isdir(secrets_dir) else []:
        directory = os.path.join(secrets_dir, name)
        if name.startswith(extension_gen.EXT_SCOPE) and name not in table and os.path.isdir(directory) \
                and not os.path.islink(directory):
            write_key_files(directory, {})
            with contextlib.suppress(OSError):
                os.rmdir(directory)
            report.append(f"{name}: removed")
    if missing:
        raise MissingKeys("; ".join(missing), report, changed)
    return report, changed


def ensure_vault_key(state: str) -> bool:
    """The connector vault's key (scripts/connector_vault.py): 32 random bytes, mode 600, in the secrets
    scope directory, made once. Never replaced: a new key would leave every sealed connector secret unopenable.
    Returns whether it was made now."""
    path = os.path.join(state, "secrets", "connector-vault.key")
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    # Leftovers of interrupted runs (key bytes nobody uses) go, also when the key exists. Only old ones: a
    # younger temporary file may be another run's, between its write and its link.
    for name in os.listdir(d):
        if name.startswith("connector-vault.key.tmp"):
            try:
                if time.time() - os.lstat(os.path.join(d, name)).st_mtime > 600:
                    os.unlink(os.path.join(d, name))
            except OSError:
                pass
    if os.path.lexists(path):
        return False
    tmp = f"{path}.tmp-{pysecrets.token_hex(8)}"     # random: runs never share, a leftover blocks nobody
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pysecrets.token_bytes(32))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        if os.getuid() == 0:
            # as write_private: the scheduler (the installation's user) must be able to read it
            owner = os.stat(d)
            os.chown(tmp, owner.st_uid, owner.st_gid)
        os.link(tmp, path)                  # fails rather than replace a key another run made meanwhile
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    fsync_dir(d)
    return True


def _holds_its_line(path: str, name: str) -> bool:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().startswith(name + "=")
    except FileNotFoundError:
        return False


def write_suslik_keys(keys_dir: str, secrets: dict[str, str], notify_token_copy: str) -> list[str]:
    """The Suslik server's key files (mode 600) from the installation's secrets, plus the shared secret
    between it and the assistant's notify skill: generated once, kept in `bot-notify.token`, copied to
    `notify_token_copy`. Returns the file names whose content changed. Never prints a value."""
    changed = []

    def put(path: str, text: str) -> None:
        try:
            with open(path, encoding="utf-8") as f:
                if f.read() == text:
                    return
        except FileNotFoundError:
            pass
        write_private(path, text)
        changed.append(os.path.basename(path))

    os.makedirs(keys_dir, mode=0o700, exist_ok=True)
    for name, fname in GATEWAY_KEYS.items():
        path = os.path.join(keys_dir, fname)
        if secrets.get(name):
            put(path, secrets[name])
        elif _holds_its_line(path, name):
            # An earlier version wrote the secrets.env line (`NAME=value`) instead of the value, and wrote
            # it for an empty value too: such a file is sent as the key. Without a value, no file.
            os.remove(path)
            changed.append(fname)
    token_path = os.path.join(keys_dir, "bot-notify.token")
    try:
        with open(token_path, encoding="utf-8") as f:
            token = f.read().strip()
    except FileNotFoundError:
        token = ""
    if not token:
        token = pysecrets.token_hex(32)
        put(token_path, token)
    # The bearer between the Suslik server and the connector (scripts/connector.py), made once. Both read
    # it on every call, so making it restarts nothing (not in `changed`).
    connect_path = os.path.join(keys_dir, "connect.token")
    try:
        with open(connect_path, encoding="utf-8") as f:
            has_connect = bool(f.read().strip())
    except FileNotFoundError:
        has_connect = False
    if not has_connect:
        write_private(connect_path, pysecrets.token_hex(32))
    try:
        with open(notify_token_copy, encoding="utf-8") as f:
            copied = f.read()
    except FileNotFoundError:
        copied = None
    if copied != token:
        write_private(notify_token_copy, token)
    return changed


# A bind mount's line in a `volumes:` list: `- SOURCE:TARGET[:MODE]`, SOURCE a path or a ${...} expression.
BIND_LINE = re.compile(r"^\s*-\s+((?:\$\{|\./|/)[^\s#]*)")
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?])((?:[^{}]|\{[^{}]*\})*))?\}")
# Container targets whose host directory holds secrets or private state: mode 700 (the gateway also
# refuses a group- or world-readable state directory and tries to chmod it, which fails when it is not its own).
PRIVATE_BIND_TARGETS = {"/home/node/.config/openclaw": 0o700, "/oc-state": 0o700}


def compose_expand(text: str, lookup) -> str:
    """Compose's interpolation of ${VAR}, ${VAR:-default}, ${VAR-default}, ${VAR:?error} (nested defaults too)."""
    def one(m: re.Match) -> str:
        value, op, default = lookup(m.group(1)), m.group(2) or "", m.group(3) or ""
        if op.endswith("-") and (value is None or (op == ":-" and value == "")):
            return compose_expand(default, lookup)
        return value or ""
    prev = None
    while prev != text:
        prev, text = text, VARIABLE.sub(one, text)
    return text


def compose_lookup(get):
    """A variable as compose sees it: the environment, then config/instance.env and .env (scripts/stack's
    --env-file order); None when unset."""
    dotenv = read_env_lines(os.path.join(ROOT, ".env"))

    def lookup(key: str):
        if key in os.environ:
            return os.environ[key]
        if key in dotenv:
            return dotenv[key].split("=", 1)[1]
        if key == "PROJECT_ROOT":
            return ROOT
        return get(key) or None
    return lookup


def compose_binds(compose_text: str, lookup, root: str) -> list[tuple[str, str, str]]:
    """(expression, host path, container path) of every bind mount in a compose file; relative paths
    are taken from `root` (scripts/stack runs compose with --project-directory ROOT)."""
    out = []
    for line in compose_text.splitlines():
        m = BIND_LINE.match(line)
        if not m:
            continue
        parts = compose_expand(m.group(1), lookup).split(":")
        if len(parts) < 2 or not parts[0] or not parts[1].startswith("/"):
            continue                                        # a tmpfs (`/tmp:size=...`) or not a mount at all
        out.append((m.group(1), os.path.normpath(os.path.join(root, parts[0])), os.path.normpath(parts[1])))
    return out


def make_openclaw_bind_dirs(compose_text: str, lookup, root: str, oc_dir: str, uid: int, gid: int) -> list[str]:
    """Create every directory stack/compose.yml bind-mounts from the assistant's tree (OPENCLAW_CONFIG_DIR,
    or any OPENCLAW_* directory setting) that does not exist yet. Docker would create a missing bind
    source as root, and the gateway (uid:gid) then cannot chmod or write its own state: it crash-loops on
    `EPERM chmod .../state`. As root, these directories (also existing root-owned ones) go to uid:gid.
    Taken from the compose file, not a list, so a new mount is covered when it is added. Returns what it made.
    The same for the mount point of every mount inside the tree's own mount (the checkout's skills, hooks and bin
    over a home that lives elsewhere): Docker makes a missing mount point in the home, as root too."""
    oc_dir = os.path.normpath(os.path.join(root, oc_dir))
    made = []
    binds = compose_binds(compose_text, lookup, root)
    inside = [t for _, s, t in binds if s == oc_dir]
    points = [(os.path.join(oc_dir, os.path.relpath(t, top)), "") for _, _, t in binds for top in inside
              if t.startswith(top + "/")]
    for src, target in [(s, t) for e, s, t in binds if s == oc_dir or s.startswith(oc_dir + os.sep)
                        or "${OPENCLAW_" in e] + points:
        missing, p = [], src
        while not os.path.lexists(p):
            missing.append(p)
            p = os.path.dirname(p)
        if not missing and not os.path.isdir(src):
            continue                                        # a file mount: rendered by someone else
        for d in reversed(missing):
            os.mkdir(d)
            os.chmod(d, 0o755)                              # whatever the umask
            made.append(d)
        if os.getuid() == 0:
            for d in missing or [src]:
                if missing or os.stat(d).st_uid == 0:       # also one Docker made as root before this fix
                    os.chown(d, uid, gid)
        if target in PRIVATE_BIND_TARGETS:
            try:
                os.chmod(src, PRIVATE_BIND_TARGETS[target])
            except PermissionError:
                pass                                        # not ours and we are not root: left as it is
    return made


def make_paired_dir(setup_dir: str, uid: int, gid: int) -> str:
    """`<setup_dir>/paired.d`, where the Suslik server leaves the first-pairing marker the setup status
    endpoint watches. Docker would create a missing bind source as root, and the server (uid:gid) could then
    not write the marker. As root the directory (and a missing setup_dir, mode 700) is handed to uid:gid;
    otherwise it is made if possible. Returns "" when it could not be made (the caller says so)."""
    path = os.path.join(setup_dir, "paired.d")
    try:
        if not os.path.isdir(setup_dir):
            os.makedirs(setup_dir, mode=0o700)
            if os.getuid() == 0:
                os.chown(setup_dir, uid, gid)
        os.makedirs(path, mode=0o700, exist_ok=True)
        if os.getuid() == 0:
            os.chown(path, uid, gid)
    except OSError:
        return ""
    return path


def make_connector_dirs(state: str, uid: int, gid: int, home: str | None = None) -> list[str]:
    """`<state>/connectors` (700: sealed secrets and the owner's definitions live under it) and its
    `_registry` (755: a copy of registry.json alone, mounted read-only by graph-tools, which runs as another
    user). Docker would create a missing bind source as root, and the connector service could then not write
    registry.json; as root they are handed to uid:gid. Returns the directories it looked after.

    graph-tools mounts `_registry` on every installation, the connector module or not, so when Docker made it,
    it also made every missing directory above it as root: `<home>/.local/state/suslik` among them, where the
    scheduler then could not make its own directory and restarted for ever. With `home` (DATA_DIR/home), each
    directory between it and `state` is made too (755) and, as root, handed to uid:gid when it is root's."""
    out = []
    if home:
        rel = os.path.relpath(state, home)
        if rel.startswith(os.pardir):
            raise ValueError(f"{state} is not under {home}")
        path = home
        for part in rel.split(os.sep):
            path = os.path.join(path, part)
            made = not os.path.isdir(path)
            if made:
                os.mkdir(path, 0o755)
                os.chmod(path, 0o755)
            if os.getuid() == 0 and (made or os.stat(path).st_uid == 0):
                os.chown(path, uid, gid)
    for sub, mode in (("connectors", 0o700), ("connectors/_registry", 0o755)):
        path = os.path.join(state, sub)
        os.makedirs(path, mode=mode, exist_ok=True)
        os.chmod(path, mode)
        if os.getuid() == 0:
            os.chown(path, uid, gid)
        out.append(path)
    return out


def proto_constant(name: str) -> str:
    """A text constant of frontdesk/proto.py, read without importing it: the host has no `cryptography`, and the name is
    written there once (OPEN_DIR: desk-core's open asks, which the backup leaves out)."""
    with open(os.path.join(ROOT, "frontdesk", "proto.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and [getattr(t, "id", None) for t in node.targets] == [name] \
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return node.value.value
    raise LookupError(f"frontdesk/proto.py has no text constant {name}")


OPEN_DIR = proto_constant("OPEN_DIR")
# the directories on every installation (make_circles_dirs): (path, mode, backed up). Phase 1's: bearer/ is a token
# the gateway makes again; the rest is the owner's. Phase 5 (§11): keyring/ (the keyring's master key and sealed keys,
# 700, only it mounts), keyring-sock/<caller>/ (a Unix socket and its token per caller; each caller mounts only its
# own), sealed/ (contour-seal's store), and the keyring's own key, published key and marks as a reader of the owner's
# chains. keys/ and marks/ are not backed up, as for the front desk's (CIRCLES_DIRS). desk/ is desk-core's (there too);
# the keyring mounts its recovery/ (the recovery codes' blobs) read-only for a restore.
CIRCLES_BASE_DIRS = (("", 0o755, True), ("core", 0o700, True), ("defs", 0o755, True), ("labels", 0o755, True),
                     ("bearer", 0o750, False),
                     ("keyring", 0o700, True), ("keyring-sock", 0o750, True), ("keyring-sock/graph-tools", 0o750, True),
                     ("keyring-sock/contour-seal", 0o750, True), ("sealed", 0o750, True), ("anchor", 0o755, True),
                     ("log", 0o755, True), ("pub", 0o755, True), ("pub/keyring", 0o755, True), ("keys", 0o700, False),
                     ("keys/keyring", 0o700, False), ("marks", 0o755, False), ("marks/keyring", 0o700, False),
                     ("desk", 0o700, True), ("desk/recovery", 0o700, True))
# circles' directories beyond phase 1's, and who writes each (the circles design, §4): (path, mode, backed up). Every
# one belongs to the installation's user, as the services that write them run as PUID (desk-llm, which writes nothing,
# runs as nobody with the installation's group and reads only its bearer's directory). Reader-only directories are
# written by one service each; the rest of the stack mounts them read-only. "Backed up" is §4's column:
# connectors/platform/circles/connector.json leaves out exactly the ones marked False (tests/test_stack.py pins it).
CIRCLES_DIRS = (
    ("anchor", 0o755, True),                             # ./install module login circles
    ("log", 0o755, True), ("log/approvers", 0o755, True), ("log/askers", 0o755, True), ("log/release", 0o755, True),
    ("log/changes", 0o755, True), ("log/content", 0o755, True),          # desk-core
    ("log/names", 0o755, False),                         # desk-core: the names-only snapshot for graph-tools
    ("desk", 0o700, True),                               # desk-core: circles.db
    # the devices' key-agreement keys and the wrapped audit keys: desk-core, and the genesis login once
    ("devices", 0o700, True),
    (OPEN_DIR, 0o700, False),                            # desk-core: open asks' clear text (§7.6)
    ("check-in", 0o700, False),
    ("check-in/auto", 0o700, False), ("check-in/flags", 0o700, False),   # desk-core -> the day signer (its binds)
    ("check-in/hisdays", 0o700, False),
    ("release", 0o755, False), ("release-head", 0o755, False),           # desk-export (rebuilt)
    ("desk-export", 0o700, True),                        # desk-export's own state: its sequence counters, kept
    ("days", 0o755, False), ("days-head", 0o755, False),                 # the day signer (rebuilt)
    ("day-signer", 0o700, True),                         # the day signer's own state: its auto ledger, kept
    ("digest", 0o755, False), ("digest/export", 0o755, False), ("digest/horizon", 0o755, False),
    ("calendar", 0o700, False), ("registry", 0o755, False),              # calendar-horizon; the registry snapshot
    ("trips-found", 0o755, False),                       # trip-detect: the trips it found (made again each run)
    ("jobs", 0o755, False),                              # scripts/circles-jobs.sh: when each job last succeeded
    ("queue", 0o700, False),                             # desk-gate
    ("llm-proxy", 0o700, False),                         # desk-llm-proxy: hashes of the texts it served, not kept
    # the genesis (frontdesk/genesis.py, run by suslik-connect as the user): an enrolment's session, the app's bundle
    # and the app path's first-use pin, all of one enrolment only
    ("enrol", 0o700, False), ("enrol-in", 0o700, False), ("enrol-app", 0o700, False),
    ("keys", 0o700, False), ("pub", 0o755, True), ("marks", 0o755, False),
)
# One key directory (700) and one public-key directory per component that signs; one mark directory per reader.
# draft-check is gone, but the genesis pins its key: desk-core signs with it the `proceed` old app builds still wait
# for (frontdesk/core_decide.py legacy_verdict), so its key directory stays.
CIRCLES_COMPONENTS = ("desk-core", "desk-gate", "desk-export", "day-signer", "desk-llm-proxy", "draft-check")
CIRCLES_READERS = ("desk-gate", "desk-export", "day-signer", "desk-llm-proxy")
# The bearers, keys/<client>-<server>/bearer; the gateway's copy of its own also goes to DATA_DIR/suslik/keys.
CIRCLES_BEARERS = ("suslik-gateway-desk-core", "desk-gate-desk-core", "desk-core-desk-llm", "desk-llm-desk-llm-proxy",
                   "desk-gate-desk-egress", "desk-llm-proxy-desk-egress")
# desk-llm runs as nobody with the installation's group added (stack/compose.yml group_add): its two bearers are 0640
# in a 0750 directory, readable by the user and that group, never by others. Every other bearer is 0600 in a 0700 one.
GROUP_READABLE_BEARERS = ("desk-core-desk-llm", "desk-llm-desk-llm-proxy")
# module federation's two bearers (make_federation_dirs): their directories are mounted into desk-core and desk-egress,
# so they are there, empty, before the module is on
FEDERATION_BEARERS = ("federation-local", "desk-egress-federation")
# the gateway's bearer's name before it was suslik-gateway-desk-core (make_desk_dirs removes it)
RENAMED_BEARER = "gateway-desk-core"


EXPERIMENTAL_COMPOSE = "stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml"


def gateway_key_file(setting: str = "SUSLIK_DESK_BEARER_FILE", compose: str = "stack/compose.yml") -> str:
    """The file in DATA_DIR/suslik/keys (the gateway's /keys) its copy of a bearer goes to: the name the compose file
    gives the gateway in `setting`, written there alone."""
    with open(os.path.join(ROOT, compose), encoding="utf-8") as f:
        names = re.findall(rf"^ +{setting}: /keys/([a-z-]+\.token)$", f.read(), re.M)
    if len(names) != 1:
        raise LookupError(f"{compose} does not name the gateway's {setting} once, in /keys")
    return names[0]


def gateway_copy(data_dir: str, name: str, token: str, uid: int, gid: int) -> None:
    copy = os.path.join(data_dir, "suslik", "keys", name)
    os.makedirs(os.path.dirname(copy), exist_ok=True)
    write_private(copy, token)
    if os.getuid() == 0:
        os.chown(copy, uid, gid)


def make_bearer(path: str, mode: int, uid: int, gid: int) -> str:
    """The bearer in `path`, made once and kept, its mode and owner re-applied."""
    try:
        with open(path, encoding="ascii") as f:
            token = f.read().strip()
    except (FileNotFoundError, UnicodeDecodeError):
        token = ""
    if len(token) < 43:
        token = pysecrets.token_urlsafe(32)
        write_private(path, token, mode=mode)
    os.chmod(path, mode)
    if os.getuid() == 0:
        os.chown(path, uid, gid)
    return token


def make_setup_bearer(data_dir: str, uid: int, gid: int) -> str:
    """An experimental instance's: the gateway's bearer for circles-setup, which takes the app's genesis bundle there
    in suslik-connect's place (stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml)."""
    d = os.path.join(data_dir, "circles", "keys", "suslik-gateway-circles-setup")
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    if os.getuid() == 0:
        os.chown(d, uid, gid)
    gateway_copy(data_dir, gateway_key_file("SUSLIK_CIRCLES_SETUP_BEARER_FILE", EXPERIMENTAL_COMPOSE),
                 make_bearer(os.path.join(d, "bearer"), 0o600, uid, gid), uid, gid)
    return d


def make_desk_dirs(data_dir: str, uid: int, gid: int) -> list[str]:
    """The front desk's directories, keys and bearers (module circles): made here, for the installation's user, before
    Docker would make a missing bind source as root; their modes re-applied on every run (the ownership map). A bearer
    is made once and kept; the gateway's copy follows it."""
    root = os.path.join(data_dir, "circles")
    subs = [(d, m) for d, m, _ in CIRCLES_DIRS] + [(f"keys/{c}", 0o700) for c in CIRCLES_COMPONENTS] \
        + [(f"pub/{c}", 0o755) for c in CIRCLES_COMPONENTS] + [(f"marks/{r}", 0o755) for r in CIRCLES_READERS] \
        + [(f"keys/{b}", 0o750 if b in GROUP_READABLE_BEARERS else 0o700) for b in CIRCLES_BEARERS] \
        + [(f"keys/{b}", 0o750) for b in FEDERATION_BEARERS]
    out = []
    for sub, mode in subs:
        path = os.path.join(root, sub)
        os.makedirs(path, mode=mode, exist_ok=True)
        os.chmod(path, mode)
        if os.getuid() == 0:
            os.chown(path, uid, gid)
        out.append(path)
    for b in CIRCLES_BEARERS:
        token = make_bearer(os.path.join(root, "keys", b, "bearer"), 0o640 if b in GROUP_READABLE_BEARERS else 0o600,
                            uid, gid)
        if b == "suslik-gateway-desk-core":
            gateway_copy(data_dir, gateway_key_file(), token, uid, gid)
    # The gateway's bearer under its name before #140 (keys/gateway-desk-core): the renamed one exists by now and the
    # gateway's copy follows it, so the old one is a secret nothing reads and nothing rotates, and it goes. A link is
    # removed as a link, never followed.
    old = os.path.join(root, "keys", RENAMED_BEARER)
    if os.path.lexists(old):
        if os.path.islink(old) or not os.path.isdir(old):
            os.unlink(old)
        else:
            shutil.rmtree(old)
    return out


# The Docker releases whose embedded DNS no longer forwards lookups from `internal: true` networks to the host's
# resolver (CVE-2024-29018, GHSA-mq39-4gv4-mvpx: fixed in 26.0.0, backported to 25.0.5 and 23.0.11). Below them a
# compromised front-desk container could send data out in DNS names, so circles refuses to start.
DOCKER_DNS_FIXED = ((26, 0, 0), (25, 0, 5), (23, 0, 11))


def docker_dns_safe(version: str) -> bool:
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", version or "")
    if not m:
        return False
    v = tuple(int(x) for x in m.groups())
    if v >= DOCKER_DNS_FIXED[0]:
        return True
    return any(v[:2] == fixed[:2] and v >= fixed for fixed in DOCKER_DNS_FIXED[1:])


def circles_refusals(get, modules: set, docker_version: str) -> list[str]:
    """Why module circles may not run here (the circles design, §13), or []."""
    if "circles" not in modules:
        return []
    out = []
    if "suslik" not in modules:
        out.append("circles needs module suslik")
    if get("STACK_LAYOUT", "legacy") != "hardened":
        out.append("circles needs the hardened layout (STACK_LAYOUT=hardened)")
    if get("GATEWAY_GOOGLE_ACTIONS", "off").lower() in ("on", "1", "true", "yes"):
        out.append("circles refuses GATEWAY_GOOGLE_ACTIONS=on: the assistant would hold the calendar's tokens")
    if not docker_dns_safe(docker_version):
        out.append(f"circles needs Docker 26, 25.0.5 or 23.0.11 or newer (CVE-2024-29018); this daemon is "
                   f"{docker_version or 'unknown'}")
    if why := settings.push_hosts_problem(get("DESK_PUSH_HOSTS", "") or ""):
        out.append(why)
    return out


def docker_server_version(run=subprocess.run) -> str:
    try:
        r = run(["docker", "version", "--format", "{{.Server.Version}}"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def circles_on(get, modules) -> bool:
    """The front desk runs here: module circles, or an experimental instance's deliberate
    COMPOSE_PROFILES=experimental-circles, which scripts/stack honours only where EXPERIMENTAL_OF_DATA_DIR is set and
    reads as it does (commas, spaces or both)."""
    if "circles" in modules:
        return True
    profiles = (get("COMPOSE_PROFILES", "") or "").replace(",", " ").split()
    return bool(get("EXPERIMENTAL_OF_DATA_DIR", "")) and "experimental-circles" in profiles


def front_desk(get, modules, docker_version=docker_server_version) -> tuple[list[str], list[str]]:
    """(why it may not run, the directories made): the circles refusals, then make_desk_dirs, whichever way the front
    desk came on (circles_on). Off: ([], []), and Docker is not asked; federation without it is refused."""
    if not circles_on(get, modules):
        if "federation" in modules:      # set by hand: ./install adds what a module needs
            return ["module federation needs module circles: ./install module add federation turns both on"], []
        return [], []
    refused = circles_refusals(get, set(modules) | {"circles"}, docker_version())
    if refused:
        return refused, []
    return [], make_desk_dirs(get("DATA_DIR"), int(get("PUID") or 1000), int(get("PGID") or 1000))


def front_desk_alone(get, modules, docker_version=docker_server_version) -> int:
    """`stack-init.py --front-desk`: the directories, keys and bearers the front desk's services mount, and nothing
    else of this installation (an experimental instance starts them at every ship, scripts/experimental.py). Safe to
    run again: what is there is kept. Prints no key and no bearer."""
    refused, made = front_desk(get, modules, docker_version)
    for why in refused:
        print(f"stack-init: {why}", file=sys.stderr)
    if refused:
        return 1
    if not made:
        print("circles: the front desk is off; nothing done")
        return 0
    # the ones every installation has, which the front desk's services mount too (its logs, labels and definitions)
    owner = int(get("PUID") or 1000), int(get("PGID") or 1000)
    made += make_circles_dirs(get("DATA_DIR"), *owner)
    made.append(make_subcap_dir(ROOT, *owner))
    if get("EXPERIMENTAL_OF_DATA_DIR"):
        made.append(make_setup_bearer(get("DATA_DIR"), *owner))
    print(f"circles: {len(set(made))} front-desk directories and their bearers in place")
    return 0


def circles_bearer_wanted(get, modules) -> bool:
    """Whether graph-tools's /circles routes are open to the gateway here: where something calls them (the front desk,
    circles_on; an experimental instance's Memory ▸ Contours, SUSLIK_CIRCLES_DIR; task profiles, whose plain routes
    take the same bearer). Elsewhere there is no token, and those routes answer 404 like an unknown path."""
    return (circles_on(get, modules) or bool(get("SUSLIK_CIRCLES_DIR", ""))
            or get("SUSLIK_TASK_PROFILES", "") == "on")


def make_circles_dirs(data_dir: str, uid: int, gid: int, missing_only: bool = False, bearer: bool = True) -> list[str]:
    """`<DATA_DIR>/circles` (docs/CIRCLES.md §4): one writer per directory, made here before Docker makes them as root.
    core/ (700) and defs/ are the gateway's, labels/ the labelling job's, bearer/ holds the token graph-tools's
    /circles routes take from the gateway (made once, 0640; the assistant never mounts it). Every installation has
    the directories: the gateway and graph-tools mount them whether circles is on or not. As root they are handed to
    uid:gid. The token only where circles is on (`bearer`, circles_bearer_wanted): off, one left from before is
    removed, so the routes answer 404. `missing_only`: what is there is left as it is, whoever owns it, and no token is
    made or removed (a ship's use)."""
    out = []
    root = os.path.join(data_dir, "circles")
    for sub, mode, _ in CIRCLES_BASE_DIRS:
        path = os.path.join(root, sub) if sub else root
        if missing_only and os.path.isdir(path):
            continue
        os.makedirs(path, mode=mode, exist_ok=True)
        os.chmod(path, mode)
        if os.getuid() == 0:
            os.chown(path, uid, gid)
        out.append(path)
    if missing_only:
        return out
    token = os.path.join(root, "bearer", "token")
    if not bearer:
        with contextlib.suppress(FileNotFoundError):
            os.remove(token)
        return out
    try:
        with open(token, encoding="utf-8") as f:
            has = bool(f.read().strip())
    except FileNotFoundError:
        has = False
    if not has:
        write_private(token, pysecrets.token_hex(32), mode=0o640)
    return out


def make_federation_dirs(data_dir: str, uid: int, gid: int) -> list[str]:
    """Module federation (docs/CIRCLES.md §10.10, §13): federation's own directories, and its two bearers, each made
    once. `<DATA_DIR>/federation/mls-durable` is backed up, `mls-secrets`, `tip` and `marks` never are
    (connectors/platform/federation). In `<DATA_DIR>/circles/keys/`: `federation-local` (desk-core's bearer for
    federation's local interface) and `desk-egress-federation` (federation's bearer at desk-egress, whose client for
    federation exists only while this file does). fed-signer's plain key lives on its own Docker volume, not here; it
    writes the key sealed to the owner's recovery key to `<DATA_DIR>/federation/root-sealed` (group-writable, backed
    up), which is all a restore needs besides the recovery code."""
    out = []
    for sub, mode in (("federation", 0o750), ("federation/mls-durable", 0o700), ("federation/mls-secrets", 0o700),
                      ("federation/tip", 0o700), ("federation/marks", 0o700), ("federation/root-sealed", 0o770),
                      ("circles/anchor", 0o755), ("circles/log", 0o755), ("circles/pub", 0o755),
                      ("circles/keys", 0o750), ("circles/keys/federation-local", 0o750),
                      ("circles/keys/desk-egress-federation", 0o750)):
        path = os.path.join(data_dir, sub)
        made = not os.path.isdir(path)
        os.makedirs(path, mode=mode, exist_ok=True)
        if made or sub.startswith("federation"):
            os.chmod(path, mode)
        if os.getuid() == 0 and (made or os.stat(path).st_uid == 0):
            os.chown(path, uid, gid)
        out.append(path)
    for name in FEDERATION_BEARERS:
        token = os.path.join(data_dir, "circles", "keys", name, "bearer")
        try:
            with open(token, encoding="utf-8") as f:
                has = bool(f.read().strip())
        except FileNotFoundError:
            has = False
        if not has:
            # url-safe and long enough for desk-egress's bearer rule (32+ characters of [A-Za-z0-9_-])
            write_private(token, pysecrets.token_urlsafe(36), mode=0o640)
    return out


def own_private_dir(d: str, uid: int, gid: int) -> str:
    """`d` made (700) for the installation's user: as root, a directory root owns (Docker makes a missing bind source as
    root) is handed to uid:gid. As that user, a directory someone else owns is left as it is and the reason returned,
    so a secrets sync (secrets-apply, the scheduler) goes on instead of failing on its chmod (2026-12-07: mcp-custom,
    made by Docker, stopped an app's key change from reaching the assistant). "" when it is the user's, 700."""
    os.makedirs(d, mode=0o700, exist_ok=True)
    owner = os.stat(d).st_uid
    if os.getuid() == 0:
        if owner == 0:
            os.chown(d, uid, gid)
        os.chmod(d, 0o700)
        return ""
    if owner != os.getuid():
        return (f"{d} belongs to uid {owner}, not this user (Docker made it): run ./install as root once, "
                f"or: sudo chown {uid}:{gid} {d}")
    os.chmod(d, 0o700)
    return ""


def make_subcap_dir(root: str, uid: int, gid: int) -> str:
    """`<checkout>/data/graph-subcap`: the state of the cap every caller of the owner's Claude subscription shares
    (graphiti-feeder/subscription_cap.py). desk-llm-proxy, which runs as the installation's user, writes it too, so it
    is made here before Docker makes it as root, and as root one Docker made is handed to uid:gid (the feeders run as
    root and write it all the same). What is in it is left as it is: a file root made is replaced, never written in
    place, and its lock is taken read-only."""
    d = os.path.join(root, "data", "graph-subcap")
    os.makedirs(d, mode=0o755, exist_ok=True)
    if os.getuid() == 0 and os.stat(d).st_uid == 0:
        os.chown(d, uid, gid)
    return d


def make_roster_dir(state: str, uid: int, gid: int, root: str) -> str:
    """`<state>/roster`, where the people panel (graph-ui) writes roster.json and the feeders, graph-tools and the
    meetings server read it (stack/compose.yml mounts it at /roster), handed to uid:gid as root so Docker does not
    make it as root. A roster.json an older version left in the checkout (graphiti-feeder/) is moved there once;
    when both exist the one here wins and the checkout's is left for the owner. Returns what it did ("" for
    nothing)."""
    d = os.path.join(state, "roster")
    os.makedirs(d, mode=0o755, exist_ok=True)
    if os.getuid() == 0:
        os.chown(d, uid, gid)
    old, new = os.path.join(root, "graphiti-feeder", "roster.json"), os.path.join(d, "roster.json")
    if not os.path.isfile(old):
        return ""
    if os.path.exists(new):
        return f"{old} is left as it was: {new} is the roster now (remove the old one when it is not needed)"
    tmp = new + ".tmp"
    shutil.copy2(old, tmp)
    if os.getuid() == 0:
        os.chown(tmp, uid, gid)
    os.replace(tmp, new)
    fsync_dir(d)
    os.unlink(old)
    return f"moved {old} to {new}"


def helper_run(image: str, *argv: str) -> list[str]:
    """`docker run` of a short-lived helper of this installation. The project label and
    no-new-privileges let it through the stack's Docker proxy (stack/dockerproxy/proxy.py), so the
    connector (scripts/connector.py), which switches modules on from the apps, can run this script too."""
    project = settings.get("COMPOSE_PROJECT_NAME") or "mybot"
    return ["docker", "run", "--rm", "-i", "--network", "none", "--label", f"com.docker.compose.project={project}",
            "--security-opt", "no-new-privileges:true", image, *argv]


def caddy_hash(password: str) -> str:
    """bcrypt via the Caddy image; the password goes in on stdin, never on a command line."""
    r = subprocess.run(helper_run(CADDY_IMAGE, "caddy", "hash-password"), input=password + "\n", capture_output=True,
                       text=True, timeout=180, check=True)
    return r.stdout.strip().splitlines()[-1]


def authelia_random_user() -> tuple[str, str]:
    """(password, argon2 digest) from the Authelia image's own generator."""
    r = subprocess.run(helper_run(AUTHELIA_IMAGE, "authelia", "crypto", "hash", "generate", "argon2", "--random",
                                  "--random.length", "24"),
                       capture_output=True, text=True, timeout=180, check=True)
    pw = re.search(r"Random Password: (\S+)", r.stdout)
    digest = re.search(r"Digest: (\S+)", r.stdout)
    if not pw or not digest:
        raise SystemExit("stack-init: could not read Authelia's generated password")
    return pw.group(1), digest.group(1)


def rclone_obscure(value: str) -> str:
    """rclone's config-file encoding of a password (stdin in, never on a command line)."""
    r = subprocess.run(helper_run(RCLONE_IMAGE, "obscure", "-"),
                       input=value, capture_output=True, text=True, timeout=300, check=True)
    return r.stdout.strip()


def media_config(store: str, obscure=rclone_obscure) -> tuple[str, str]:
    """(rclone.conf, key backup) for a fresh encrypted media store: `store` is a local directory, or an object-store
    remote's path (MEDIA_STORE_REMOTE, e.g. suslik-media-s3:<bucket>/media). The two passwords never change."""
    password, salt = pysecrets.token_urlsafe(32), pysecrets.token_urlsafe(32)
    conf = ("# Encrypted media store (rclone crypt). Written by scripts/stack-init.py.\n"
            "[mediacrypt]\ntype = crypt\n"
            f"remote = {store}\n"
            f"password = {obscure(password)}\npassword2 = {obscure(salt)}\n")
    backup = ("Media encryption keys. Without them the stored media cannot be read.\n"
              "Keep a copy somewhere that is not this server.\n"
              f"password: {password}\npassword2: {salt}\n")
    return conf, backup


def ensure_media_store(mdir: str, remote: str = "", obscure=None) -> str:
    """Make the encrypted store's [mediacrypt] remote once: where MEDIA_STORE_REMOTE says (the S3 bucket setup or the
    apps chose; its S3 remote is already in the file, scripts/backup_dest.py write_media_remote), else in the store
    directory on this server's disk. A file that has [mediacrypt] is never touched: its keys open what is stored.
    Returns what to print, '' when nothing was made."""
    conf_path = os.path.join(mdir, "config", "rclone.conf")
    try:
        with open(conf_path, encoding="utf-8") as f:
            existing = f.read()
    except FileNotFoundError:
        existing = None
    if existing is not None and "[mediacrypt]" in existing:
        return ""
    conf, backup = media_config(remote or os.path.join(mdir, "store"), **({"obscure": obscure} if obscure else {}))
    write_private(conf_path, (existing.rstrip("\n") + "\n\n" if existing and existing.strip() else "") + conf)
    write_private(os.path.join(mdir, "config", "KEY-BACKUP.txt"), backup)
    where = "in the bucket (" + remote.split(":", 1)[0] + ")" if remote else "on this server's disk"
    return f"media: new encrypted store {where}; copy {mdir}/config/KEY-BACKUP.txt off this server"


def media_settings(get) -> str:
    """The media pipeline's settings file (MEDIA_S3_ENV), read by the Telegram and WhatsApp
    importers: where media goes and how notes link to it. No secret in it; the link secret is
    named by its path. Links follow the auth mode, so the file is rewritten on every run."""
    data = get("DATA_DIR")
    if get("MEDIA_PROXY_BASE"):
        base = get("MEDIA_PROXY_BASE").rstrip("/")
    elif get("AUTH_MODE", "local") == "domain":
        base = f"{'http' if get('EDGE_TLS', 'auto') == 'off' else 'https'}://{get('DOMAIN')}/secure/media"
    else:
        base = f"http://127.0.0.1:{get('EDGE_HTTP_PORT', '8080')}/secure/media"
    return ("# Written by scripts/stack-init.py on every run; changes here are lost.\n"
            f'S3_REMOTE="{get("MEDIA_REMOTE", "mediacrypt:")}"\n'
            f'MEDIA_PROXY_BASE="{base}"\n'
            f'MEDIA_HMAC_SECRET_FILE="{data}/media/config/hmac.secret"\n')



def refresh_panel(data: str, run=subprocess.run) -> bool:
    """Writes the secrets panel's key list again (scripts/refresh-secrets-status.py) on every run, so a key this
    version adds (a further WhatsApp phone's) reaches the panel and the apps' Settings ▸ Secrets without waiting for
    the next change of a secret. Only on a server whose panel is set up (its API token is there) and as the user
    who owns it: the files must stay the panel's. False when it did not run or failed."""
    token = os.path.join(data, "internal-api.token")
    try:
        if os.stat(token).st_uid != os.getuid():
            return False
    except OSError:
        return False
    r = run([sys.executable, os.path.join(ROOT, "scripts", "refresh-secrets-status.py")], cwd=ROOT, check=False,
            env={**os.environ, "PANEL_DATA": data}, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        print("secrets panel: could not refresh its key list (scripts/refresh-secrets-status.py)", file=sys.stderr)
        return False
    return True

def main(argv: list[str]) -> int:
    get, modules = settings.get, set(settings.get_list("MODULES"))
    if get("STACK_LAYOUT", "legacy") != "hardened":
        print("stack-init: STACK_LAYOUT is not 'hardened' in config/instance.env — this host "
              "runs the legacy layout; nothing done.", file=sys.stderr)
        return 1
    if "--circles-dirs" in argv:
        try:
            made = make_circles_dirs(get("DATA_DIR"), int(get("PUID") or 1000), int(get("PGID") or 1000), missing_only=True)
        except OSError as e:
            print(f"stack-init: a circles folder could not be made: {e}", file=sys.stderr)
            return 1
        print("".join(f"made {d}\n" for d in made), end="")
        return 0
    if "--front-desk" in argv:
        return front_desk_alone(get, modules)
    state = get("STATE_DIR") or os.path.join(ROOT, "state")
    google = get("GATEWAY_GOOGLE_ACTIONS", "off").lower() in ("on", "1", "true", "yes")

    env_path = os.path.join(ROOT, ".env")
    known = set(read_env_lines(env_path))
    add = missing_bootstrap(known, modules)
    if "suslik" in modules:
        add.update(egress_refuse(get, known))
    if add and "--secrets" not in argv:
        old = open(env_path, encoding="utf-8").read() if os.path.exists(env_path) else ""
        if old and not old.endswith("\n"):
            old += "\n"
        write_private(env_path, old + "".join(f"{k}={v}\n" for k, v in add.items()))
        print(f".env: added {', '.join(add)}")

    cat = _catalogue()
    for line in cat.refused:
        print(f"descriptions: {line}", file=sys.stderr)
    for line in unknown_scopes(cat):
        print(f"descriptions: {line}: no service reads that scope; its keys reach nothing", file=sys.stderr)
    keys_dir = os.path.join(get("DATA_DIR"), "suslik", "keys") if get("DATA_DIR") else ""
    addition = next((arg.partition("=")[2] for arg in argv if arg.startswith("--google-add=")), "")
    gateway_file = os.path.join(state, "secrets", "gateway.env")
    before = read_env_lines(gateway_file) if addition and google and "--secrets" in argv else {}
    lacking = ""
    try:
        report, changed = write_secret_scopes(state, google, cat=cat, modules=frozenset(modules), keys_dir=keys_dir,
                                              reply_provider=get("SELFADMIN_REPLY_PROVIDER", ""))
    except MissingKeys as e:
        lacking, report, changed = e.args
    for line in report:
        print(f"secrets/{line}")
    if lacking:
        # Everything else is still done; the exit status says it, so ./install and secrets-apply stop here.
        print(f"stack-init: secrets.env lacks a key a module that is on needs ({lacking}); that file was left as it "
              "was. Set the key: ./install secret NAME", file=sys.stderr)
    key_made = ensure_vault_key(state)
    if key_made:
        print("secrets/connector-vault.key: made")
    if "suslik" in modules:
        data = get("DATA_DIR")
        oc_dir = settings.openclaw_home(ROOT)
        for sub in ("data", "keys"):
            os.makedirs(os.path.join(data, "suslik", sub), exist_ok=True)
        # cx-egress's control socket (mode 600, made by the proxy): only the scheduler and suslik-connect, which
        # run as the same user, can ask it to grant a run its domains. Made here so Docker does not make it as root.
        os.makedirs(os.path.join(data, "cxegress"), mode=0o700, exist_ok=True)
        os.makedirs(os.path.join(oc_dir, "media", "inbound", "suslik"), exist_ok=True)
        # the connectors proxy's routes and keys (scripts/connectors_more.py writes them, the proxy mounts them)
        for sub in ("slack", "mcp-custom", "garmin"):
            why = own_private_dir(os.path.join(data, "home", ".local", "state", "suslik", sub),
                                  int(get("PUID") or 1000), int(get("PGID") or 1000))
            if why:
                print(f"WARNING: {why}", file=sys.stderr)
        keys = write_suslik_keys(os.path.join(data, "suslik", "keys"), env_values(ROOT),
                                 os.path.join(oc_dir, "credentials", "suslik-notify.token"))
        print(f"suslik: {len(keys)} key file(s) written")
        setup_dir = get("SETUP_STATE_DIR") or "/var/lib/suslik-setup"
        if not make_paired_dir(setup_dir, int(get("PUID") or 1000), int(get("PGID") or 1000)):
            print(f"suslik: could not create {setup_dir}/paired.d (run ./install as root once): "
                  "the setup page cannot switch itself off after the first pairing")
    else:
        keys = []
    if "--secrets" in argv:
        # the Suslik server's key files are not a scope (they are files, not an env file) but a change
        # to one needs the same restart
        services = scope_services(cat)
        if before and "gateway" in changed and only_new_google_token(before, read_env_lines(gateway_file), addition):
            changed.remove("gateway")
        print("restart:" + "".join(f" {svc}" for scope in changed for svc in services.get(scope, []))
              + (" suslik-gateway" if keys else ""))
        return 1 if lacking else 0

    for d in (get("VAULT_HOST_DIR"), os.path.join(get("VAULT_HOST_DIR"), "Telegram"),
              os.path.join(get("DATA_DIR"), "home"), os.path.join(ROOT, "secrets-panel", "data"),
              # Memgraph's snapshots + WAL and its log: made here, so they belong to the installation's
              # user (the container runs as it) instead of being created by Docker as root
              os.path.join(get("DATA_DIR"), "memgraph", "data"), os.path.join(get("DATA_DIR"), "memgraph", "log"),
              os.path.join(ROOT, "graph-ui", "data"), os.path.join(settings.openclaw_home(ROOT), "people-registry"),
              get("OPENCLAW_WORKSPACE_DIR") or os.path.join(settings.openclaw_home(ROOT), "workspace"),
              # the memory import's books, which the scheduler's jobs write and the gateway reads
              os.path.join(ROOT, "data", "memory-import")):
        os.makedirs(d, exist_ok=True)
    # graph-tools mounts connectors/_registry on every installation: made here, with every directory above it,
    # before Docker makes the missing ones as root (make_connector_dirs)
    make_connector_dirs(os.path.join(get("DATA_DIR"), "home", ".local", "state", "suslik"),
                        int(get("PUID") or 1000), int(get("PGID") or 1000), home=os.path.join(get("DATA_DIR"), "home"))
    # circles: the gateway's store and definitions, the labelling job's labels, graph-tools's bearer where circles is
    # on (make_circles_dirs)
    make_circles_dirs(get("DATA_DIR"), int(get("PUID") or 1000), int(get("PGID") or 1000),
                      bearer=circles_bearer_wanted(get, modules))
    # the front desk (module circles, or an experimental instance's experimental-circles profile): refused where it may
    # not run, else its directories, keys and bearers
    refused, made = front_desk(get, modules)
    if refused:
        for why in refused:
            print(f"stack-init: {why}", file=sys.stderr)
        return 1
    if made:
        make_subcap_dir(ROOT, int(get("PUID") or 1000), int(get("PGID") or 1000))
        print(f"circles: {len(made)} front-desk directories and their bearers in place")
    # federation: its MLS directories and its bearers, only with the module on (make_federation_dirs)
    if "federation" in modules:
        make_federation_dirs(get("DATA_DIR"), int(get("PUID") or 1000), int(get("PGID") or 1000))
    moved = make_roster_dir(os.path.join(get("DATA_DIR"), "home", ".local", "state", "suslik"),
                            int(get("PUID") or 1000), int(get("PGID") or 1000), ROOT)
    if moved:
        print(f"roster: {moved}")
    # who this server is, whether it is new, and which vault key opens its saved logins (scripts/server_proof.py):
    # a key that is gone or replaced is said on every run, never made again in silence
    _, lost = server_proof.ensure_identity(os.path.join(get("DATA_DIR"), "home", ".local", "state", "suslik"),
                                           os.path.join(state, "secrets", "connector-vault.key"),
                                           fresh="NEO4J_PASSWORD" not in known, key_made=key_made)
    if lost:
        print(f"WARNING: {lost}", file=sys.stderr)
    os.chmod(os.path.join(ROOT, "secrets-panel", "data"), 0o700)
    refresh_panel(os.path.join(ROOT, "secrets-panel", "data"))
    with open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8") as f:
        made = make_openclaw_bind_dirs(f.read(), compose_lookup(get), ROOT,
                                       settings.openclaw_home(ROOT),
                                       int(get("PUID") or 1000), int(get("PGID") or 1000))
    if made:
        print(f"openclaw: made {len(made)} mounted director{'y' if len(made) == 1 else 'ies'}")

    values = site_values(get, modules)
    tdir = os.path.join(ROOT, "stack")
    if "auth" in modules:
        mode = get("AUTH_MODE", "local")
        if mode not in ("local", "domain"):
            raise SystemExit("stack-init: AUTH_MODE must be local or domain")
        if mode == "domain" and not values["DOMAIN"]:
            raise SystemExit("stack-init: AUTH_MODE=domain needs DOMAIN")
        # One file per mode: switching modes must not overwrite a login that was not read yet.
        first_login = os.path.join(state, "auth", "initial-password.txt" if mode == "local"
                                   else "initial-password-portal.txt")
        if mode == "local":
            hash_file = os.path.join(state, "auth", "password.bcrypt")
            if not os.path.exists(hash_file):
                password = pysecrets.token_urlsafe(18)
                write_private(hash_file, caddy_hash(password) + "\n")
                write_private(first_login, f"user: {values['AUTH_USER']}\npassword: {password}\n")
                print(f"auth: generated the login; read it once from {first_login}")
            values["AUTH_PASSWORD_HASH"] = open(hash_file, encoding="utf-8").read().strip()
        else:
            adir = os.path.join(state, "auth", "authelia")
            for name in ("session", "storage", "jwt"):
                p = os.path.join(adir, "secrets", name)
                if not os.path.exists(p):
                    write_private(p, pysecrets.token_hex(48))
            os.makedirs(os.path.join(adir, "data"), exist_ok=True)
            users = os.path.join(adir, "users_database.yml")
            if not os.path.exists(users):
                password, digest = authelia_random_user()
                email = (settings.get_list("OWNER_EMAILS") or [f"{values['AUTH_USER']}@{values['DOMAIN']}"])[0]
                write_private(users, "users:\n"
                              f"  {values['AUTH_USER']}:\n"
                              f"    displayname: \"{get('OWNER_NAME', values['AUTH_USER'])}\"\n"
                              f"    password: \"{digest}\"\n"
                              f"    email: \"{email}\"\n"
                              "    groups:\n      - admins\n")
                write_private(first_login, f"user: {values['AUTH_USER']}\npassword: {password}\n")
                print(f"auth: generated the login; read it once from {first_login}")
            with open(os.path.join(tdir, "auth", "authelia.configuration.yml.tmpl"), encoding="utf-8") as f:
                write_private(os.path.join(adir, "configuration.yml"), render_template(f.read(), values, modules), 0o644)
        with open(os.path.join(tdir, "auth", f"Caddyfile.{mode}.tmpl"), encoding="utf-8") as f:
            write_private(os.path.join(state, "auth", "Caddyfile"), render_template(f.read(), values, modules), 0o644)
        print(f"auth: rendered the {mode} proxy config")

    if "suslik" in modules and get("SUSLIK_PUBLIC_NAME"):
        write_private(os.path.join(state, "public", "Caddyfile"), public_caddyfile({
            "SUSLIK_PUBLIC_NAME": get("SUSLIK_PUBLIC_NAME"), "SUSLIK_FALLBACK_NAME": get("SUSLIK_FALLBACK_NAME"),
            "SUSLIK_TLS": get("SUSLIK_TLS", "acme"), "PUBLIC_EDGE_MODE": get("PUBLIC_EDGE_MODE", "full"),
            "STACK_NET": get("STACK_NET", ""), "ASKER_PUBLIC_NAME": get("ASKER_PUBLIC_NAME"),
            "FEDERATION_PUBLIC_NAME": get("FEDERATION_PUBLIC_NAME", "")},
            frozenset(modules)), 0o644)
        print("suslik: rendered the public name's proxy config")

    if "sync" in modules:
        ini = os.path.join(state, "sync", "livesync.ini")
        with open(os.path.join(tdir, "sync", "livesync.ini.tmpl"), encoding="utf-8") as f:
            write_private(ini, render_template(f.read(), values, modules), 0o644)
        print("sync: CouchDB settings in place")

    if "media" in modules:
        mdir = os.path.join(get("DATA_DIR"), "media")
        os.makedirs(os.path.join(mdir, "store"), exist_ok=True)
        if not os.path.exists(os.path.join(mdir, "config", "hmac.secret")):
            write_private(os.path.join(mdir, "config", "hmac.secret"), pysecrets.token_hex(32))
        made = ensure_media_store(mdir, get("MEDIA_STORE_REMOTE"))
        if made:
            print(made)
        write_private(get("MEDIA_S3_ENV") or os.path.join(mdir, "config", "media.env"), media_settings(get), 0o644)
        print("media: link secret, rclone config and the importers' media settings in place")

    if "telegram" in modules:
        # The backup's data home must exist and be ours before its container first mounts it
        # (Docker would create a missing one as root).
        home = get("TELEGRAM_BACKUP_DIR")
        if not home:
            raise SystemExit("stack-init: module telegram needs TELEGRAM_BACKUP_DIR")
        for sub_dir in ("config", "data", "logs", "vault", "home"):
            os.makedirs(os.path.join(home, sub_dir), exist_ok=True)
        os.chmod(os.path.join(home, "config"), 0o700)
        print("telegram: backup data home in place")

    if "whatsapp" in modules:
        # The importer's sandbox (token, encrypted and decrypted backup) lives in the data
        # directory; the scripts reach it as whatsapp-importer/data, as on the first host.
        wa, link = get("WHATSAPP_DATA_DIR"), os.path.join(ROOT, "whatsapp-importer", "data")
        if not wa:
            raise SystemExit("stack-init: module whatsapp needs WHATSAPP_DATA_DIR")
        os.makedirs(os.path.join(wa, "tokens"), mode=0o700, exist_ok=True)
        os.chmod(wa, 0o700)
        if not os.path.lexists(link):
            os.symlink(wa, link)
        print("whatsapp: importer data directory in place")

    oc = os.path.join(settings.openclaw_home(ROOT), "openclaw.json")
    if not os.path.exists(oc):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "render-openclaw.py"),
                            "--write", oc], check=False)
        print("gateway: rendered openclaw.json" if r.returncode == 0 else "gateway: render FAILED")
        return r.returncode or (1 if lacking else 0)
    print("gateway: openclaw.json exists; left as is (scripts/render-openclaw.py --compare shows drift)")
    return 1 if lacking else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
