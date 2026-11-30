# SPDX-License-Identifier: AGPL-3.0-only
"""More connectors for the apps (Settings ▸ Connections ▸ More Connectors, and the setup step's "Add a connector"),
served by the connector (scripts/connector.py) next to the six connections it already has:

    slack      a Slack workspace, by the User OAuth Token of the owner's own small Slack app (scripts/slack_mcp.py)
    garmin     the owner's Garmin Connect data for the assistant's garmin skill (garmin-sync/)
    fireflies  a key that switches a feature on (Settings ▸ Secrets has the key; listed here so it can be found)
    flights    the same: live flight prices
    custom     the owner's own MCP servers: a URL and, when it needs one, a header with a key

Where the secrets go (docs/SECURITY.md "Each service gets only its own secrets"): never into secrets.env, never to the
assistant. A Slack token and a custom server's header value are files (mode 600) under MYBOT_STATE_DIR that only the
connectors proxy (stack/connectors/proxy.Caddyfile, service connectors-proxy) mounts; it adds them to each request.
The assistant's gateway gets an MCP server entry without credentials (http://connectors-proxy:8000/...), set with
`openclaw config set` (OpenClaw reloads MCP servers without a restart). Garmin's email and password are sealed in
the connector vault (scripts/connector_vault.py) and its saved session is in MYBOT_STATE_DIR/connectors/garmin/state,
which only the scheduler's job and this connector reach; no file holds the password. The assistant reads the synced store.

Nothing here logs or answers back a value: a token, a password or a header value comes in once and goes to its file.
Stdlib only; every effect on the machine goes through the connector's Host (tests/test_connectors_more.py).
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import connectors_registry as registry  # noqa: E402

PROXY = "connectors-proxy"
PROXY_URL = f"http://{PROXY}:8000"
MAX_CUSTOM = 12
PROBE_TIMEOUT_S = 20
GARMIN_STEP_S = 60

# A custom server: the name the owner gives it, its address and its header.
NAME_RE = re.compile(r"^[^\x00-\x1f\x7f<>{}\"\\]{1,40}$")
ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$")
PATH_RE = re.compile(r"^/[A-Za-z0-9/_.~%:@!$&'*+,;=-]{0,400}$")
HEADER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
VALUE_RE = re.compile(r"^[\x21-\x7e]([\x20-\x7e]{0,4094}[\x21-\x7e])?$")
# Headers the proxy and the protocol own: a custom server's key never replaces one of them.
RESERVED = {"host", "content-length", "content-type", "connection", "transfer-encoding", "te", "upgrade", "keep-alive",
            "cookie", "accept", "accept-encoding", "mcp-session-id", "mcp-protocol-version", "forwarded", "via",
            "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip"}

LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
CODE_RE = re.compile(r"^[0-9]{4,10}$")


class Refused(Exception):
    """Answered as {error, code} with `status` (the connector's own Refused has the same shape)."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.extra = status, code, {}


def field(name: str, label: str, secret: bool = False, placeholder: str = "", pattern: str = "", hint: str = "") -> dict:
    return {"name": name, "label": label, "secret": secret, "placeholder": placeholder, "pattern": pattern, "hint": hint}


ACCOUNT_FIELD = field("label", "Workspace nickname", placeholder="work", pattern=LABEL_RE.pattern, hint="a-z, 0-9 and _, starting with a letter")
GARMIN_FIELDS = [
    field("email", "Garmin email", placeholder="you@example.com", pattern=EMAIL_RE.pattern, hint="the email you sign in to Garmin Connect with"),
    field("password", "Garmin password", secret=True),
]
GARMIN_CODE = [field("code", "Code from Garmin", placeholder="123456", pattern=CODE_RE.pattern, hint="digits")]



def account_fields(spec: dict) -> list[dict]:
    """The sign-in form of a connector that takes several accounts: a nickname for each, and the token's own field
    from the description's `token` sign-in (its label, pattern, hint and placeholder)."""
    token = next((a for a in spec.get("auth", []) if a.get("kind") == "token"), None) or {}
    f = token.get("field") or {}
    return [ACCOUNT_FIELD, field("token", f.get("label", "Token"), secret=True, placeholder=f.get("placeholder", ""),
                                 pattern=f.get("pattern", ""), hint=f.get("hint", ""))]


def has_form(spec: dict) -> bool:
    """A connector the owner signs in to with a form the helper drives (a password and the code that may follow)."""
    return any(a.get("kind") == "form" for a in spec.get("auth", []))


def has_accounts(spec: dict) -> bool:
    """A connector of the `tools` facet that takes one token for each of several accounts."""
    return "tools" in spec.get("facets", ()) and spec.get("multiple") is True


# What each connector is, in the order the apps show them: the checkout's connectors/catalog/*/connector.json
# (scripts/connectors_registry.py). `blurb` says what it adds, `reads` what it can see.
CATALOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "connectors", "catalog")
CATALOG: list[dict] = registry.catalog_view(CATALOG_DIR)
IDS = [c["id"] for c in CATALOG]


# -- talking MCP --------------------------------------------------------------------------------------------------

def _rpc_answer(raw: str) -> dict:
    """The JSON-RPC answer in a body that is plain JSON or a stream of server-sent events."""
    text = raw.strip()
    if text.startswith("{"):
        return json.loads(text)
    for line in text.splitlines():
        if line.startswith("data:"):
            data = line[5:].strip()
            if data.startswith("{"):
                v = json.loads(data)
                if "result" in v or "error" in v:
                    return v
    raise ValueError("no JSON-RPC answer")


# Where urllib would connect for a full URL, split as urllib splits it. Anything else in the host (user info, %, \,
# non-ASCII) is unclear, so it doesn't match.
ORIGIN_RE = re.compile(r"(https?)://(?:\[([0-9a-f:.]+)\]|([a-z0-9._-]+))(?::([0-9]{0,5}))?(?=[/?#]|\Z)", re.I | re.A)
MOVED = ("This server sent Suslik to another address. Suslik didn't send your key there. "
         "If you trust that address, add it directly.")
UNREADABLE = "The server's answer could not be read"


def _origin(url: str) -> tuple | None:
    """(scheme, host, port) of an address, or None when they aren't clear. An empty port is the default one, as for
    urllib; an IPv6 address is its bytes; a name is compared as text (xn-- and a last dot too)."""
    m = ORIGIN_RE.match(url)
    if not m:
        return None
    scheme = m[1].lower()
    port = int(m[4]) if m[4] else 443 if scheme == "https" else 80
    try:
        host = ipaddress.IPv6Address(m[2]).packed if m[2] else m[3].lower()
    except ValueError:
        return None
    return (scheme, host, port) if 0 < port < 65536 else None


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Follows redirects as urllib does, for one request. The owner's headers go only to the same scheme, host and
    port; when that isn't clear, they don't go. The session id never goes to another address that isn't https.
    What is dropped stays dropped: each request is made from the one before it."""

    def __init__(self, headers: dict):
        self.names = [name.capitalize() for name in headers]        # as urllib keeps them
        self.dropped = False
        self.plain = False

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        if new.type != "https":
            self.plain = True
        there = _origin(new.full_url)                               # not req.host: a proxy changes it
        if there is None or there != _origin(req.full_url):
            for name in self.names:
                if new.has_header(name):
                    new.remove_header(name)
                    self.dropped = True
            if new.type != "https":
                new.remove_header("Mcp-session-id")
        return new


def _next_session(url: str, final: str, sid: str | None, session: str) -> str:
    """The session id for the next request: the answer's `sid`, when it came from the owner's address or both
    addresses are https. Otherwise the one there was."""
    here = _origin(url)
    if not sid or here is not None and here == _origin(final):
        return sid or session
    return sid if all(u.lower().startswith("https://") for u in (url, final)) else session


def _can_add(url: str, final: str) -> bool:
    """Whether `final` is another address, and one the owner could add: the same checks as add_custom."""
    try:
        host, _, _ = split_url(final)
    except (Refused, ValueError):
        return False
    if _origin(final) in (None, _origin(url)):
        return False
    found = resolve(host)
    return bool(found) and all(public_address(a) for a in found)


def probe_mcp(url: str, headers: dict, timeout: float = PROBE_TIMEOUT_S) -> list[str]:
    """The tool names an MCP server (streamable HTTP) lists, asked as the gateway would: initialize, then tools/list.
    `headers` (the owner's) go only to the address's own scheme, host and port (_Redirects).
    Raises Refused 422 with a sentence for the owner that never contains a header value or an address, or 502 with a
    fixed one when the answer can't be read: the gateway keeps no 5xx for a retry with the same Idempotency-Key."""
    session = ""

    def post(body: dict) -> tuple[dict | None, str]:
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **headers}
        if session:
            h["Mcp-Session-Id"] = session
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=h, method="POST")
        redirects = _Redirects(headers)
        try:
            with urllib.request.build_opener(redirects).open(req, timeout=timeout) as r:
                sid = _next_session(url, r.geturl(), r.headers.get("Mcp-Session-Id"), session)
                if redirects.plain:             # an id from a path with an http step isn't used, wherever it ended
                    sid = session
                raw = r.read(4 * 1024 * 1024).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and redirects.dropped and body["method"] == "initialize" and _can_add(url, e.url):
                raise Refused(422, "refused", MOVED) from None
            raise
        return (_rpc_answer(raw) if "id" in body else None), sid

    try:
        init, session = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "suslik-connect", "version": "1"}}})
        if not isinstance(init, dict) or "result" not in init:
            raise Refused(422, "not_mcp", "The server answered, but not as an MCP server")
        post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools, _ = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        listed = (tools or {}).get("result", {}).get("tools")
        if not isinstance(listed, list):
            raise Refused(422, "not_mcp", "The server did not list its tools")
        return sorted(str(t.get("name", "")) for t in listed if isinstance(t, dict))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise Refused(422, "refused", f"The server refused the request (HTTP {e.code}): check the header and its value") from None
        if e.code in (404, 405, 406):
            raise Refused(422, "not_mcp", f"No MCP server answers at this address (HTTP {e.code}). Suslik speaks streamable HTTP; "
                                          "the address usually ends in /mcp") from None
        raise Refused(422, "unreachable", f"The server answered HTTP {e.code}") from None
    except Refused:
        raise
    except (TimeoutError, socket.timeout):
        raise Refused(422, "unreachable", f"The server did not answer within {int(timeout)} seconds") from None
    except urllib.error.URLError as e:
        why = e.reason.__class__.__name__ if not isinstance(e.reason, str) else "no connection"
        if isinstance(e.reason, (TimeoutError, socket.timeout)):
            raise Refused(422, "unreachable", f"The server did not answer within {int(timeout)} seconds") from None
        raise Refused(422, "unreachable", f"Could not reach the server ({why})") from None
    except (ValueError, OSError):
        raise Refused(422, "not_mcp", "The server's answer is not MCP") from None
    except Exception:               # uncaught, its text would be logged
        raise Refused(502, "connector_error", UNREADABLE) from None


# Runs inside the gateway's container: the path the assistant takes (gateway → proxy → server). Prints the tool names
# as JSON, or "ERROR <what>".
GATEWAY_PROBE = r"""
import json, sys, urllib.error, urllib.request
URL = sys.argv[1]
def post(body, sid=None):
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if sid:
        h["Mcp-Session-Id"] = sid
    r = urllib.request.urlopen(urllib.request.Request(URL, data=json.dumps(body).encode(), headers=h), timeout=30)
    sid = r.headers.get("Mcp-Session-Id") or sid
    raw = r.read().decode()
    for line in raw.splitlines():
        if line.startswith("data:") and ('"result"' in line or '"error"' in line):
            raw = line[5:]
    return (json.loads(raw) if raw.strip() else {}), sid
try:
    _, sid = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "suslik-check", "version": "1"}}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    tools, _ = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid)
    print(json.dumps(sorted(t["name"] for t in tools["result"]["tools"])))
except urllib.error.HTTPError as e:
    print("ERROR HTTP", e.code)
except Exception as e:
    print("ERROR", type(e).__name__)
"""


def resolve(host: str) -> list[str]:
    try:
        return sorted({a[4][0] for a in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
    except (socket.gaierror, UnicodeError, OSError):
        return []


def public_address(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_global and not a.is_multicast


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24].strip("-")
    if not s or not s[0].isalpha():
        s = ("mcp-" + s)[:24].strip("-")
    return s


def shown_url(host: str, path: str) -> str:
    """The address as the apps show it: a path that may hold a key (a long segment, as some services put one there)
    is shortened to /…."""
    parts = [p for p in path.split("/") if p]
    if len(path) > 40 or any(len(p) > 16 for p in parts):
        return f"https://{host}/…"
    return f"https://{host}{path}"


def split_url(url: str) -> tuple[str, int, str]:
    """(host, port, path) of an https address a custom server may have, else Refused 400 saying what is wrong."""
    u = str(url or "").strip()
    if len(u) > 500:
        raise Refused(400, "bad_value", "The address is too long")
    p = urllib.parse.urlsplit(u)
    if p.scheme != "https":
        raise Refused(400, "bad_value", "The address starts with https://")
    if p.username or p.password or "@" in p.netloc:
        raise Refused(400, "bad_value", "Put the key in the header, not in the address")
    if p.query or p.fragment or "?" in u or "#" in u:
        raise Refused(400, "bad_value", "An address with ?… or #… is not taken: put a key in the header instead")
    try:
        host = (p.hostname or "").encode("idna").decode("ascii").lower()
        port = p.port or 443
    except (ValueError, UnicodeError):
        raise Refused(400, "bad_value", "That is not a server address") from None
    if not HOST_RE.match(host):
        raise Refused(400, "bad_value", "The address needs a server name, like mcp.example.com")
    path = p.path or "/"
    if not PATH_RE.match(path) or "/../" in path + "/" or "/./" in path + "/":
        raise Refused(400, "bad_value", "The address's path has characters Suslik does not take")
    return host, port, path


# -- the connectors -------------------------------------------------------------------------------------------------

class More:
    """The catalog's state and its connect/disconnect actions; `conn` is the connector (its Host, project, `up`)."""

    def __init__(self, conn, base: str | None = None):
        self.conn = conn
        self.host = conn.host
        self.base = base or os.environ.get("MYBOT_STATE_DIR") or os.path.join(
            self.host.settings().get("DATA_DIR", "/nonexistent"), "home", ".local", "state", "suslik")
        self.lock = threading.Lock()
        self.garmin_proc = None        # a Garmin sign-in waiting for the code from Garmin's email
        self.garmin_login = None       # (email, password) of that sign-in: in memory only, until sealed or dropped
        self.problems: dict[str, tuple[str, float]] = {}   # connector -> (why the last try failed, when)
        self._slack = None
        self.registry = registry.Registry(
            os.path.join(self.base, "connectors"), CATALOG_DIR, env=registry.orchestrator(
                os.path.join(self.base, "connectors"), CATALOG_DIR,
                os.environ.get("CX_VAULT_KEY") or os.path.join(self.base, "secrets", "connector-vault.key")),
            sources=registry.Sources(settings=self.host.settings), episodes=self.episodes_in_memory,
            # an extension with a legacy module: seeded from MODULES once, and switched in MODULES too (§5.3)
            modules=getattr(conn, "installed_modules", None), switch=getattr(conn, "switch_module", None),
            # the compose fragments of the service extensions that are on, for scripts/stack (§4.5)
            fragments_file=registry.fragments_file(os.environ, os.environ.get("MYBOT_ROOT") or registry.ROOT),
            # the modules he installed himself, listed read-only (docs/modules/owner-modules.md)
            owner=getattr(conn, "owner_modules", None), containers=getattr(conn, "owner_containers", None))

    def episodes_in_memory(self, source: str) -> int:
        """How many episodes of a connector's source the feeder has put into memory: the keys of its state file
        (connectors-feeder-state-<id>.json, `fed`), which the stack mounts read-only (CX_FEEDER_STATE_DIR). 0 when
        there is no such file (not fed yet, or the state moved aside by a removal)."""
        folder = os.environ.get("CX_FEEDER_STATE_DIR")
        cid = source[3:] if source.startswith("cx-") else source
        if not folder or not registry.orch.ID_RE.fullmatch(cid):
            return 0
        try:
            with open(os.path.join(folder, f"connectors-feeder-state-{cid}.json"), encoding="utf-8") as f:
                fed = json.load(f).get("fed")
        except (OSError, ValueError, AttributeError):
            return 0
        return len(fed) if isinstance(fed, dict) else 0

    # paths
    def slack_dir(self) -> str:
        return os.path.join(self.base, "slack")

    def custom_dir(self) -> str:
        return os.path.join(self.base, "mcp-custom")

    def garmin_dir(self) -> str:
        """The old layout's directory (plain login, session): only read to clean up, never written."""
        return os.path.join(self.base, "garmin")

    def garmin_home(self) -> str:
        return os.path.join(self.base, "connectors", "garmin")

    def garmin_state(self) -> str:
        return os.path.join(self.garmin_home(), "state")

    def vault(self):
        """The connector vault, opened with the key the stack gives this service (CX_VAULT_KEY)."""
        import sys
        scripts = os.path.dirname(os.path.abspath(__file__))
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        from connector_vault import Vault
        key = os.environ.get("CX_VAULT_KEY") or os.path.join(self.base, "secrets", "connector-vault.key")
        return Vault(key, os.path.join(self.base, "connectors"))

    def slack(self):
        if self._slack is None:
            self._slack = self.conn.load_script("suslik_slack_mcp", "scripts/slack_mcp.py")
        return self._slack

    # -- what the apps see
    def state(self) -> dict:
        have = self.host.secrets()
        labels = self.conn.key_labels()
        out = []
        view = {c["id"]: c for c in self.registry.view(have)["connectors"]
                if not any(has_form(s) for s in CATALOG if s["id"] == c["id"])}
        for spec in CATALOG:
            if spec["id"] in view:                       # a connector the engine runs, whose sign-in is the registry's (a form's is below)
                out.append(view.pop(spec["id"]))
                continue
            c = {k: spec[k] for k in ("id", "title", "kind", "blurb", "reads", "multiple")}
            c.update(state="off", detail="", accounts=[], fields=[], steps=list(spec["steps"]), link=spec.get("link"),
                     needsKeys=[])
            if has_accounts(spec):
                accounts = [{"label": label, "name": f"{m.get('team') or m.get('team_id') or '?'} ({m.get('user') or m.get('user_id') or '?'})"}
                            for label, m in sorted(self.slack().public_meta(self.slack_dir()).items())]
                c.update(accounts=accounts, fields=account_fields(spec), link={"title": "Create the Slack app", "url": self.slack_app_link()})
                if accounts:
                    c.update(state="connected", detail="Connected: " + ", ".join(a["name"] for a in accounts))
            elif has_form(spec):
                email = self.garmin_email()
                with self.lock:
                    waiting = self.garmin_proc is not None
                if waiting:
                    c.update(state="waiting", fields=GARMIN_CODE, detail="Garmin sent you a code: enter it to finish")
                elif email and self.garmin_needs_signin():
                    c.update(state="failed", accounts=[{"label": "account", "name": email}], fields=GARMIN_FIELDS,
                             detail="Sign in to Garmin again")
                elif email:
                    c.update(state="connected", accounts=[{"label": "account", "name": email}], detail=self.garmin_detail(email))
                else:
                    c.update(fields=GARMIN_FIELDS)
            else:
                keys = spec["keys"]
                missing = [k for k in keys if not have.get(k)]
                c["needsKeys"] = [{"key": k, "label": labels.get(k, "key")} for k in missing]
                if len(missing) < len(keys):
                    c.update(state="connected", detail="On: " + ", ".join(labels.get(k, "key") for k in keys if have.get(k)))
            why, at = self.problems.get(spec["id"], ("", 0))
            if why and c["state"] == "off":
                c.update(state="failed", detail=why)
            c.update(self.registry.extras(spec["id"]))
            out.append(c)
        out += view.values()                             # the owner's own connectors, after the catalog
        return {"connectors": out, "proposals": self.registry.proposals(), "custom": self.customs(), "customAvailable": True, "customWhy": ""}

    def slack_app_link(self) -> str:
        name = (self.host.settings().get("ASSISTANT_NAME") or "Suslik")[:35]
        return self.slack().create_app_link("", name)

    def garmin_email(self) -> str:
        """The signed-in account: the sealed email, or, until the first run of the new code has moved it, the old
        login file's."""
        try:
            sealed = self.vault().open("garmin", "email")
        except Exception:  # noqa: BLE001 - no key yet, or one that does not open: not signed in as far as we can tell
            sealed = None
        if sealed:
            return sealed.decode("utf-8", "replace")
        try:
            with open(os.path.join(self.garmin_dir(), "credentials.json"), encoding="utf-8") as f:
                return str(json.load(f).get("email") or "")
        except (OSError, ValueError, AttributeError):
            return ""

    def garmin_needs_signin(self) -> bool:
        try:
            with open(os.path.join(self.garmin_home(), "out", "status.json"), encoding="utf-8") as f:
                return str(json.load(f).get("result", "")).startswith("needs_signin")
        except (OSError, ValueError, AttributeError):
            return False

    def garmin_detail(self, email: str) -> str:
        oc = self.host.settings().get("OPENCLAW_CONFIG_DIR") or os.path.join(self.host.root, "openclaw")
        try:
            with open(os.path.join(oc, "garmin", "sync-status.json"), encoding="utf-8") as f:
                st = json.load(f)
        except (OSError, ValueError):
            return f"Connected: {email}; the first sync is running"
        last = str(st.get("last_ok") or "")
        return f"Connected: {email}; synced {last[:16].replace('T', ' ')}" if last else f"Connected: {email}; not synced yet"

    def customs(self) -> list[dict]:
        out = []
        d = self.custom_dir()
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return out
        for name in names:
            if not name.endswith(".json") or not ID_RE.match(name[:-5]):
                continue
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    m = json.load(f)
            except (OSError, ValueError):
                continue
            host = str(m.get("host") or "")
            out.append({"id": name[:-5], "name": str(m.get("name") or name[:-5]), "url": shown_url(host, str(m.get("path") or "/")),
                        "host": host, "header": str(m.get("header") or ""), "state": "connected" if m.get("ok") else "failed",
                        "detail": str(m.get("detail") or ""), "tools": int(m.get("tools") or 0), "at": int(m.get("at") or 0)})
        return out

    # -- connect and disconnect
    def connect(self, cid: str, values) -> dict:
        if cid not in IDS:
            raise Refused(404, "unknown", "No such connector")
        values = values if isinstance(values, dict) else {}
        values = {k: v for k, v in values.items() if isinstance(k, str) and isinstance(v, str) and len(v) <= 4096}
        spec = next(c for c in CATALOG if c["id"] == cid)
        if spec["kind"] == "keys":
            raise Refused(400, "bad_request", "Set its key in Settings ▸ Secrets")
        self.problems.pop(cid, None)
        if has_accounts(spec):
            self._slack_link(values)
        elif has_form(spec):
            self._garmin(values)
        else:
            self.registry.set_token(cid, values.get("token"))
        return self.one(cid)

    def disconnect(self, cid: str, account: str = "") -> dict:
        if cid not in IDS:
            raise Refused(404, "unknown", "No such connector")
        self.problems.pop(cid, None)
        spec = next(c for c in CATALOG if c["id"] == cid)
        if has_accounts(spec):
            if not LABEL_RE.match(account or ""):
                raise Refused(400, "bad_request", "Say which workspace")
            self.slack().unlink(account, self.slack_dir())
            self._gateway_server(self.slack().server_name(account), None)
            self._restart_proxy()
            self.conn.log(f"more: slack workspace {account} disconnected")
        elif has_form(spec):
            with self.lock:
                proc, self.garmin_proc = self.garmin_proc, None
            if proc:
                proc.kill()
            self.garmin_login = None
            for name in ("credentials.json", "credentials.json.pre-vault", "tokens"):
                p = os.path.join(self.garmin_dir(), name)
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    self.host.remove(p)
            shutil.rmtree(os.path.join(self.garmin_state(), "tokens"), ignore_errors=True)
            self.host.remove(os.path.join(self.garmin_home(), "on"))
            self.registry.refresh()
            try:
                self.vault().forget("garmin")
            except Exception:  # noqa: BLE001 - without its key there is nothing of ours to open, but the blobs go
                shutil.rmtree(os.path.join(self.garmin_home(), "sealed"), ignore_errors=True)
            self._module("garmin", False)
            self.conn.log("more: garmin disconnected (its synced data is kept)")
        elif spec["kind"] == "form":
            self.registry.disconnect(cid)
            self.conn.log(f"more: {cid} disconnected (its fetched data is kept)")
        else:
            raise Refused(400, "bad_request", "Clear its key in Settings ▸ Secrets")
        return self.one(cid)

    def one(self, cid: str) -> dict:
        return next(c for c in self.state()["connectors"] if c["id"] == cid)

    # -- for scripts/extension_api.py: its sign-in handlers delegate here
    @staticmethod
    def ids() -> list[str]:
        """The catalog's connectors this module signs in (connect, disconnect)."""
        return list(IDS)

    def waiting(self, cid: str) -> bool:
        """A form sign-in of `cid` is waiting for what the service sent (the emailed code)."""
        spec = next((c for c in CATALOG if c["id"] == cid), None)
        with self.lock:
            return spec is not None and has_form(spec) and self.garmin_proc is not None

    def cancel(self, cid: str) -> None:
        """Stop a form sign-in that is waiting; what is signed in already stays."""
        spec = next((c for c in CATALOG if c["id"] == cid), None)
        if spec is None or not has_form(spec):
            return
        with self.lock:
            proc, self.garmin_proc, self.garmin_login = self.garmin_proc, None, None
        if proc is not None:
            proc.kill()
            self.conn.log(f"more: {cid} sign-in cancelled")

    def _module(self, name: str, on: bool) -> None:
        mods = [m.strip() for m in self.host.settings().get("MODULES", "").split(",") if m.strip()]
        new = [m for m in mods if m != name] + ([name] if on else [])
        if new != mods:
            self.host.set_settings({"MODULES": ",".join(new)})

    # slack
    def _slack_link(self, values: dict) -> None:
        label, token = values.get("label", "").strip(), values.get("token", "").strip()
        if not LABEL_RE.match(label):
            raise Refused(400, "bad_value", "Workspace nickname: a-z, 0-9 and _, starting with a letter (up to 16)")
        if not self.slack().USER_TOKEN_RE.match(token):
            raise Refused(400, "bad_value", "User OAuth Token: it starts with xoxp-")
        self._dirs()
        try:
            meta = self.slack().link_token(label, token, self.slack_dir())
        except ValueError as e:
            raise Refused(422, "refused", f"Slack did not take the token: {str(e)[:120]}") from None
        self.conn.log(f"more: slack workspace {label} linked ({len(meta.get('scopes') or [])} scopes)")
        self._restart_proxy()
        why = self._gateway_server(self.slack().server_name(label), self.slack().server_config(label, True))
        if why:
            self.slack().forget(label, self.slack_dir())
            self._restart_proxy()
            raise Refused(502, "connector_error", why)

    # garmin
    def _garmin(self, values: dict) -> None:
        with self.lock:
            proc = self.garmin_proc
        if proc is not None and "code" in values:
            code = values["code"].strip()
            if not CODE_RE.match(code):
                raise Refused(400, "bad_value", "The code from Garmin is digits")
            proc.write(code + "\n")
            return self._garmin_follow(proc)
        if proc is not None:
            proc.kill()
            with self.lock:
                self.garmin_proc = None
        email, password = values.get("email", "").strip(), values.get("password", "")
        if not EMAIL_RE.match(email):
            raise Refused(400, "bad_value", "Garmin email: the address you sign in to Garmin Connect with")
        if not password or len(password) > 256 or "\n" in password or "\r" in password:
            raise Refused(400, "bad_value", "Garmin password: type it")
        self._dirs()
        proc = self.host.spawn(self.garmin_argv())
        with self.lock:
            self.garmin_login = (email, password)
        proc.write(json.dumps({"email": email, "password": password}) + "\n")
        self._garmin_follow(proc)

    def garmin_argv(self) -> list[str]:
        return ["python3", os.path.join(self.host.root, "garmin-sync", "login.py"), "--state", self.garmin_state()]

    def _garmin_seal(self) -> None:
        """The sign-in worked: seal the email and password (they come from the request, held in memory only), mark the
        session as one a run may keep, and switch the connector on. No file ever holds the password."""
        with self.lock:
            login, self.garmin_login = self.garmin_login, None
        if login is None:
            raise Refused(422, "refused", "The Garmin sign-in lost its details; try again")
        vault = self.vault()
        vault.seal("garmin", "email", login[0].encode())
        vault.seal("garmin", "password", login[1].encode())
        # sealed: an old plain login must not outlive this one, or a later migration would put it back over the new login
        for name in ("credentials.json", "credentials.json.pre-vault"):
            self.host.remove(os.path.join(self.garmin_dir(), name))
        shutil.rmtree(os.path.join(self.garmin_dir(), "tokens"), ignore_errors=True)
        self.host.remove(os.path.join(self.garmin_home(), "needs-signin"))     # a password run may be tried again
        tokens = os.path.join(self.garmin_state(), "tokens")
        if os.path.isdir(tokens):
            fd = os.open(os.path.join(tokens, ".from-vault-sync"), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o666)
            os.close(fd)
        fd = os.open(os.path.join(self.garmin_home(), "on"), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        self.registry.refresh()

    def _garmin_follow(self, proc) -> None:
        """Read the helper's lines until it is done, fails, or asks for the emailed code."""
        buf, end = "", self.host.now() + GARMIN_STEP_S
        while True:
            chunk = proc.read(1.0)
            if chunk is None:
                break
            buf += chunk
            lines = buf.split("\n")
            buf = lines.pop()
            for line in lines:
                try:
                    step = json.loads(line)
                except ValueError:
                    continue            # the library's own output: not ours to pass on (it may name the account)
                state = step.get("state") if isinstance(step, dict) else None
                if state == "code":
                    with self.lock:
                        self.garmin_proc = proc
                    return
                if state == "done":
                    with self.lock:
                        self.garmin_proc = None
                    proc.wait(10)
                    try:
                        self._garmin_seal()
                    except Refused:
                        raise
                    except Exception as e:  # noqa: BLE001 - the class only: nothing of the login may reach a log
                        why = "The login could not be kept safely (the connector vault is not ready); try again"
                        self.problems["garmin"] = (why, self.host.now())
                        self.conn.log(f"more: garmin sign-in not sealed ({e.__class__.__name__})")
                        raise Refused(500, "connector_error", why) from None
                    self._module("garmin", True)
                    self.conn.log("more: garmin signed in")
                    threading.Thread(target=self._garmin_first_sync, daemon=True).start()
                    return
                if state == "failed":
                    with self.lock:
                        self.garmin_proc, self.garmin_login = None, None
                    proc.wait(10)
                    why = str(step.get("message") or "Garmin did not sign in")[:200]
                    self.problems["garmin"] = (why, self.host.now())
                    raise Refused(422, "refused", why)
            if self.host.now() > end:
                break
        with self.lock:
            self.garmin_proc, self.garmin_login = None, None
        proc.kill()
        self.problems["garmin"] = ("Garmin did not answer in time; try again", self.host.now())
        raise Refused(422, "unreachable", "Garmin did not answer in time; try again")

    def _garmin_first_sync(self) -> None:
        rc, _ = self.host.run([os.path.join(self.host.root, "scripts", "garmin-sync.sh")], timeout=3600)
        self.conn.log(f"more: garmin first sync {'done' if rc == 0 else f'exit {rc}'}")

    # custom MCP servers
    def add_custom(self, body) -> dict:
        b = body if isinstance(body, dict) else {}
        name = " ".join(str(b.get("name") or "").split())
        if not NAME_RE.match(name):
            raise Refused(400, "bad_value", "Name: up to 40 letters, digits and spaces")
        host, port, path = split_url(str(b.get("url") or ""))
        header, value = str(b.get("header") or "").strip(), str(b.get("value") or "")
        if value and value != value.strip():
            value = value.strip()
        if value:
            if not HEADER_RE.match(header) or header.lower() in RESERVED or header.lower().startswith("proxy-"):
                raise Refused(400, "bad_value", "Header: a header name like Authorization or X-Api-Key")
            if not VALUE_RE.match(value):
                raise Refused(400, "bad_value", "Value: one line of printable characters")
        else:
            header = ""
        cid = slug(name)
        have = {c["id"] for c in self.customs()}
        if cid in have:
            raise Refused(409, "exists", f"There is a connector named {name} already: remove it first, or pick another name")
        if len(have) >= MAX_CUSTOM:
            raise Refused(409, "busy", f"Up to {MAX_CUSTOM} of your own servers; remove one first")
        addresses = self.host.resolve(host)
        if not addresses:
            raise Refused(422, "unreachable", f"No server is called {host}")
        if not all(public_address(a) for a in addresses):
            raise Refused(422, "private", "That address is in a private network: Suslik adds servers on the internet only")
        origin = f"https://{host}" + (f":{port}" if port != 443 else "")
        tools = self.host.probe_mcp(origin + path, {header: value} if value else {})
        self._dirs()
        d = self.custom_dir()
        if value:
            self.write_private(os.path.join(d, f"{cid}.value"), value)        # no newline: sent as is
        upstream = f"https://{host}:{port}"
        route = (f"import custom_server {cid} {upstream} {path} {host} {header}\n" if value
                 else f"import custom_open {cid} {upstream} {path} {host}\n")
        meta = {"id": cid, "name": name, "host": host, "port": port, "path": path, "header": header,
                "at": int(self.host.now()), "tools": len(tools), "ok": True, "detail": f"Connected: {len(tools)} tools"}
        self.write_private(os.path.join(d, f"{cid}.json"), json.dumps(meta, indent=2))
        self.write_private(os.path.join(d, f"{cid}.caddy"), route)
        self._restart_proxy()
        server = {"url": f"{PROXY_URL}/x/{cid}/mcp", "transport": "streamable-http", "enabled": True, "requestTimeoutMs": 60000}
        why = self._gateway_server(f"custom-{cid}", server)
        if why:
            self._forget_custom(cid)
            self._restart_proxy()
            raise Refused(502, "connector_error", why)
        self.conn.log(f"more: custom MCP server {cid} added ({len(tools)} tools)")
        return next(c for c in self.customs() if c["id"] == cid)

    def remove_custom(self, cid: str) -> dict:
        if not ID_RE.match(cid or "") or cid not in {c["id"] for c in self.customs()}:
            raise Refused(404, "unknown", "No such server")
        self._gateway_server(f"custom-{cid}", None)
        self._forget_custom(cid)
        self._restart_proxy()
        self.conn.log(f"more: custom MCP server {cid} removed")
        return {"ok": True}

    def _forget_custom(self, cid: str) -> None:
        for ext in ("caddy", "value", "json"):
            self.host.remove(os.path.join(self.custom_dir(), f"{cid}.{ext}"))

    # -- the machine
    def _dirs(self) -> None:
        for d in (self.slack_dir(), self.custom_dir(), os.path.dirname(self.garmin_home()), self.garmin_home()):
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)
        # state/ and out/ are the sandbox's: 777 behind the 700 parent (scripts/connectors_run.py prepare())
        for d in (self.garmin_state(), os.path.join(self.garmin_home(), "out")):
            os.makedirs(d, exist_ok=True)
            os.chmod(d, 0o777)

    @staticmethod
    def write_private(path: str, data: str) -> None:
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def _restart_proxy(self) -> None:
        """The proxy reads a key on every request, but a new route needs a restart (it takes a second). Starts it
        when it is not running yet (a server set up before it existed)."""
        why = self.conn.up([PROXY])
        if why:
            raise Refused(502, "connector_error", f"The connectors proxy did not start: {why}")
        rc, _ = self.host.run([self.conn.stack_path(), "restart", PROXY], timeout=120)
        if rc != 0:
            raise Refused(502, "connector_error", "The connectors proxy did not restart")
        time.sleep(self.conn.settle_s)

    def _gateway_server(self, name: str, server: dict | None) -> str:
        """Add (server) or remove (None) the assistant's MCP server `name`, then check it from inside the assistant's
        container: '' when done, else why not. OpenClaw validates the entry and reloads MCP servers without a restart."""
        gw = f"{self.conn.project()}-openclaw-gateway-1"
        path = f"mcp.servers.{name}"
        if server is None:
            rc, _ = self.host.run(["docker", "exec", gw, "openclaw", "config", "unset", path], timeout=60)
            if rc != 0:
                self.host.run(["docker", "exec", gw, "openclaw", "config", "set", f"{path}.enabled", "false", "--strict-json"],
                              timeout=60)
            return ""
        rc, out = self.host.run(["docker", "exec", gw, "openclaw", "config", "set", path,
                                 json.dumps(server, separators=(",", ":")), "--strict-json"], timeout=60)
        if rc != 0:
            self.conn.log(f"more: openclaw config set {path}: exit {rc}")
            return "The assistant did not take the new server (its settings refused it)"
        rc, out = self.host.run(["docker", "exec", "-i", gw, "python3", "-", server["url"]], input=GATEWAY_PROBE, timeout=90)
        last = (out or "").strip().splitlines()[-1:] or [""]
        try:
            tools = json.loads(last[0])
            ok = isinstance(tools, list)
        except ValueError:
            ok = False
        if not ok:
            self.conn.log(f"more: {name} from the gateway: {last[0][:80]}")
            self.host.run(["docker", "exec", gw, "openclaw", "config", "unset", path], timeout=60)
            return "The assistant could not reach the server through the connectors proxy; try again in a minute"
        return ""
