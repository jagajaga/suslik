#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The connector orchestrator: runs each connector in a sandbox container and keeps OAuth tokens fresh
(docs/modules/connectors.md).

    connectors_run.py tick          run every connector that is on and due (the scheduler's job, every 5 minutes)
    connectors_run.py run <id>      run one connector now

Trusted: it runs in the scheduler or suslik-connect, reaches Docker only through the docker proxy
(DOCKER_HOST=tcp://docker-proxy:2375, which refuses a sandbox that is not exactly `spec()`), and holds the
vault. A run is one fresh container `cx-run-<id>-<n>` on the internal `cx-sandbox` network, whose only peer is
cx-egress. The orchestrator registers the run's allowed domains with cx-egress under a one-off token, writes the
connector's one secret to the container's stdin (never an environment variable, a file or a command line),
waits at most ten minutes, then reads back what cx-egress logged, revokes the token and removes the container.

Connectors live under MYBOT_STATE_DIR/connectors/<id>/ (mode 700): definition.json, transform.py (custom
only), state/ and out/ (the only directories the sandbox may write, so mode 777 behind the 700 parent: the
sandbox user is nobody), sealed/ (the vault, never mounted). One sandbox at a time: flock on
connectors/.run.lock.

OAuth (§7): the code exchange and every refresh happen here, from the trusted side, straight to the
definition's token URL. The sandbox receives only a current access token; Oura's refresh tokens are single-use,
so a new one is sealed before the access token is used.

Garmin (§7, §8) is a catalog connector with an adapter. Its run is session first: the sandbox gets an empty
secret line and signs in from state/tokens/; the vault is not opened. Only when the run ends needing a sign-in does
the orchestrator open the sealed email and password and run once more with them on stdin. After a good run it
publishes out/store.sqlite, byte for byte, as the assistant's garmin.sqlite (never parsing it) and writes
sync-status.json beside it for the skill and the apps.

Stdlib only (plus the vault's cryptography). Nothing here logs a secret, a token or a code."""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import datetime as dt
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import select
import shutil
import socket
import ssl
import stat
import sys
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))                 # appended: the repository never shadows the stdlib
sys.path.insert(0, str(Path(__file__).resolve().parent))

from connector_vault import Vault, VaultError  # noqa: E402
from connectors.engine import definition, out  # noqa: E402


def _egress_rules():
    """cx-egress's own address rules (private, loopback, link-local, CGNAT, the stack's, the host's public
    addresses), loaded from its file so the trusted token calls and the sandbox's proxy cannot disagree."""
    import importlib.util
    spec_ = importlib.util.spec_from_file_location("cx_egress_rules", ROOT / "stack" / "cxegress" / "proxy.py")
    module = importlib.util.module_from_spec(spec_)
    spec_.loader.exec_module(module)
    return module

PROJECT_LABEL = "com.docker.compose.project"
CONNECTOR_LABEL = "suslik.connector"
CLEANUP_LABEL = "suslik.connector.cleanup"   # the registry's cleanup container: never a run's leftover
NETWORK = "cx-sandbox"
USER = "65534:65534"
MEMORY = 256 * 1024 * 1024
NANO_CPUS = 500_000_000
PIDS = 64
TIMEOUT_S = 600
SLOW_CALL_S = 180                                       # one Docker call: a CI box under load answers in a minute, not in ten seconds
GRANT_TTL_S = TIMEOUT_S + 60
TMP_SIZE = "16m"
OAUTH_STATE_TTL_S = 600
REFRESH_BEFORE_S = 300
ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MODULE_RE = re.compile(r"[a-z][a-z0-9_]{0,31}\.py")
TZ_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+/-]{0,40}")
STORE_MAX = 512 * 1024 * 1024
MODULE_MAX = 1024 * 1024
STATUS_KEYS = {"at": str, "result": str, "requests": int, "items": int, "episodes": int, "ready": int}


class Busy(Exception):
    """Another run holds the sandbox lock."""


class OAuthError(Exception):
    """A sign-in step that cannot go on; `sentence` is plain language for the owner and holds no secret."""

    def __init__(self, sentence: str):
        super().__init__(sentence)
        self.sentence = sentence


class NeedsSignin(OAuthError):
    """The saved sign-in no longer works."""


@dataclasses.dataclass
class RunResult:
    state: str                                  # ok | failed | needs_signin | timeout
    episodes: int = 0
    requests: list = dataclasses.field(default_factory=list)
    counted: bool = False                       # the run said how many (status.json `episodes`): else unknown, not 0


@dataclasses.dataclass
class Paths:
    root: str                                   # MYBOT_STATE_DIR/connectors
    engine: str                                 # <checkout>/connectors/engine
    schema: str                                 # <checkout>/connectors/schema.json
    catalog: str                                # <checkout>/connectors/catalog
    image: str = "mybot/scheduler:latest"
    project: str = "mybot"
    proxy_url: str = "http://cx-egress:3128"
    control: str = ""                           # cx-egress's control socket
    key: str = ""                               # the vault key
    secrets_env: str = ""                       # secrets.env: the OAuth client keys
    docker_host: str = "tcp://docker-proxy:2375"
    stack_net: str = "10.213.7"                 # the stack's /24: never a place a token call may go
    refuse: tuple = ()                          # the host's public addresses (CX_EGRESS_REFUSE)
    repo: str = ""                              # the checkout: where config/instance.env and the default directories are
    environ: dict = dataclasses.field(default_factory=dict, repr=False)        # the environment the path settings are read from
    setting_dirs: dict = dataclasses.field(default_factory=dict)   # a path setting -> its directory, when given outright

    def setting(self, name: str) -> str | None:
        """A path setting's directory: given outright, else the environment's, else the instance's (config/instance.env),
        else the checkout's own default for it (SETTING_DEFAULTS); None when it has none."""
        value = self.setting_dirs.get(name) or self.environ.get(name)
        if not value and self.repo:
            value = _instance_setting(self.repo, name)
            if not value and name in SETTING_DEFAULTS:
                value = os.path.join(self.repo, SETTING_DEFAULTS[name])
        return value or None

    def place(self, to) -> str | None:
        """The directory a description's location names: a string is its default, `{setting, default}` is that path
        setting's directory, else the default. A default is `setting:NAME/dir` (a directory under another path
        setting), `data:dir` (under DATA_DIR) or `checkout:dir` (in the checkout, `repo`); `checkout` is the checkout
        itself and `vault:folder` a folder of the vault (VAULT_HOST_DIR). None when it cannot be told here (`state`
        is the extension's own: <root>/<id>/state); the run then publishes nowhere."""
        default = to
        if isinstance(to, dict):
            default = to.get("default")
            # a location's own setting is read from the environment only, not instance.env; the setting its default
            # names is read from both (today's behaviour)
            given = self.setting_dirs.get(to.get("setting")) or self.environ.get(to.get("setting"))
            if given:
                return given
        if not isinstance(default, str):
            return None
        kind, _, rest = default.partition(":")
        if kind == "setting":
            name, _, sub = rest.partition("/")
            base = self.setting(name)
            return os.path.join(base, sub) if base else None
        if kind == "data":
            base = self.setting("DATA_DIR")
            return os.path.join(base, rest) if base else None
        if kind == "checkout":
            return (os.path.join(self.repo, rest) if rest else self.repo) if self.repo else None
        if kind == "vault":
            base = self.setting("VAULT_HOST_DIR")
            return os.path.join(base, rest) if base else None
        return None

    @classmethod
    def from_env(cls, environ=os.environ) -> "Paths":
        repo = environ.get("MYBOT_ROOT") or str(ROOT)
        state = environ.get("MYBOT_STATE_DIR") or os.path.expanduser("~/.local/state/suslik")
        return cls(
            repo=repo, environ=_held(environ, os.path.join(repo, "connectors", "catalog")),
            root=os.path.join(state, "connectors"),
            engine=os.path.join(repo, "connectors", "engine"),
            schema=os.path.join(repo, "connectors", "schema.json"),
            catalog=os.path.join(repo, "connectors", "catalog"),
            image=environ.get("CX_IMAGE") or "mybot/scheduler:latest",
            project=environ.get("COMPOSE_PROJECT_NAME") or "mybot",
            proxy_url=environ.get("CX_PROXY_URL") or "http://cx-egress:3128",
            control=environ.get("CX_CONTROL") or "",
            key=environ.get("CX_VAULT_KEY") or os.path.join(state, "secrets", "connector-vault.key"),
            secrets_env=environ.get("CX_SECRETS_ENV") or os.path.join(repo, "secrets.env"),
            docker_host=environ.get("DOCKER_HOST") or "tcp://docker-proxy:2375",
            stack_net=environ.get("STACK_NET") or "10.213.7",
            refuse=tuple((environ.get("CX_EGRESS_REFUSE") or "").split()))


def location_settings(node, out: set) -> None:
    """The path-setting names the locations in a description use: each {setting, default}'s setting, the setting a
    `setting:NAME/dir` default names, and DATA_DIR for a `data:` default."""
    if isinstance(node, dict):
        if isinstance(node.get("setting"), str) and isinstance(node.get("default"), str):
            out.add(node["setting"])
            kind, _, rest = node["default"].partition(":")
            out.add(rest.partition("/")[0] if kind == "setting" else "DATA_DIR" if kind == "data" else node["setting"])
        for v in node.values():
            location_settings(v, out)
    elif isinstance(node, list):
        for v in node:
            location_settings(v, out)


def _held(environ, catalog: str) -> dict:
    """Only the environment variables the catalog's locations name; the rest of the process environment is not kept."""
    names: set = set()
    try:
        ids = sorted(os.listdir(catalog))
    except OSError:
        ids = []
    for cid in ids:
        try:
            location_settings(json.loads(Path(catalog, cid, "connector.json").read_text(encoding="utf-8")), names)
        except (OSError, ValueError):
            continue
    return {k: environ[k] for k in names if k in environ}


SETTING_DEFAULTS = {"OPENCLAW_CONFIG_DIR": "openclaw"}      # a path setting's directory in the checkout, when nothing sets it


def _instance_setting(repo: str, name: str) -> str | None:
    """`name` in the instance's settings (config/instance.env), unquoted; None when it is not there."""
    value = None
    try:
        for line in Path(repo, "config", "instance.env").read_text(encoding="utf-8").splitlines():
            key, eq, rest = line.partition("=")
            if eq and key.strip() == name:
                value = rest.strip().strip('"')
    except OSError:
        pass
    return value or None


# ── the sandbox's container spec ─────────────────────────────────────────────────────────────────
def modules(cid: str, defn: dict) -> list[str]:
    """The Python files a catalog connector's sandbox is shown: its adapter and what that imports (its description's
    adapterModules, each beside it in connectors/catalog/<id>/; nothing else of the checkout)."""
    if not defn.get("adapter"):
        return []
    return [f"{defn['adapter']}.py", *(f"{m}.py" for m in defn.get("adapterModules", []))]


def spec(cid: str, defn: dict, run_no: int, paths: Paths, *, token: str = "", proof: bool = False) -> dict:
    """The Docker create body of one run (spec §6). `token` is the run's cx-egress credential: it names no
    secret of the connector, and dies with the run. The connector's own secret is never in here."""
    base = os.path.join(paths.root, cid)
    binds = [
        f"{paths.engine}:/app/connectors/engine:ro",
        f"{paths.schema}:/app/connectors/schema.json:ro",
        f"{base}/definition.json:/def/connector.json:ro",
    ]
    cmd = ["python3", "-m", "connectors.engine.run", "--def", "/def/connector.json", "--state", "/state",
           "--out", "/out"]
    if defn.get("transform"):
        binds.append(f"{base}/transform.py:/def/transform.py:ro")
        cmd += ["--transform", "/def/transform.py"]
    if defn.get("addon"):
        # an add-on's own code (and, for a proof, its tests), read-only; its inputs, which only the trusted side
        # writes, read-only at /in (connectors/engine/addon.py)
        binds.append(f"{base}/addon.py:/def/addon.py:ro")
        cmd += ["--addon", "/def/addon.py", "--in", "/in"]
        if proof:
            binds.append(f"{base}/addon_test.py:/def/addon_test.py:ro")
            cmd += ["--proof", "/def/addon_test.py"]
        binds.append(f"{base}/in:/in:ro")
        if defn["addon"].get("packages"):
            binds.append(f"{base}/lib:/packages:ro")     # its libraries (scripts/addon_packages.py)
            cmd += ["--packages", "/packages"]
    if defn.get("adapter"):
        # the catalog connector's own modules (load_definition copied them beside the definition): the adapter
        # and what it imports, each read-only under /def/; the engine imports the adapter from there
        for name in modules(cid, defn):
            binds.append(f"{base}/{name}:/def/{name}:ro")
        cmd += ["--adapter", f"/def/{defn['adapter']}.py"]
    binds += [f"{base}/state:/state:rw", f"{base}/out:/out:rw"]
    network = f"{paths.project}_{NETWORK}"
    env = [f"HTTPS_PROXY={paths.proxy_url}", f"https_proxy={paths.proxy_url}", "PYTHONPATH=/app",
           "PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1", "HOME=/tmp"]
    if token:
        env.append(f"CX_PROXY_TOKEN={token}")
    if TZ_RE.fullmatch(os.environ.get("TZ", "")):
        env.append(f"TZ={os.environ['TZ']}")        # the owner's days, for a connector that reckons in local days
    return {
        "Image": paths.image,
        "Cmd": cmd,
        "Env": env,
        "User": USER,
        "WorkingDir": "/app",
        "Labels": {PROJECT_LABEL: paths.project, CONNECTOR_LABEL: cid},
        "Tty": False,
        "OpenStdin": True,
        "StdinOnce": True,
        "AttachStdin": True,
        "AttachStdout": True,
        "AttachStderr": True,
        "HostConfig": {
            "ReadonlyRootfs": True,
            "Tmpfs": {"/tmp": f"rw,noexec,nosuid,nodev,size={TMP_SIZE}"},
            "Binds": binds,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "Memory": MEMORY,
            "MemorySwap": MEMORY,
            "NanoCpus": NANO_CPUS,
            "PidsLimit": PIDS,
            "NetworkMode": network,
            "Privileged": False,
        },
        "NetworkingConfig": {"EndpointsConfig": {network: {}}},
    }


# ── talking to Docker (Engine HTTP API, through the docker proxy) ────────────────────────────────
class _Unix(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("docker", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class Docker:
    def __init__(self, host: str, project: str = ""):
        self.project = project
        u = urllib.parse.urlsplit(host)
        if u.scheme == "unix":
            self._unix, self._addr = u.path, None
        elif u.scheme == "tcp" and u.hostname:
            self._unix, self._addr = None, (u.hostname, u.port or 2375)
        else:
            raise ValueError("DOCKER_HOST must be tcp://host:port or unix:///path")

    def _socket(self, timeout: float) -> socket.socket:
        if self._unix:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(timeout)
            s.connect(self._unix)
            return s
        return socket.create_connection(self._addr, timeout)

    def request(self, method: str, path: str, body=None, timeout: float = 60):
        conn = _Unix(self._unix, timeout) if self._unix else http.client.HTTPConnection(*self._addr, timeout=timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            conn.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
            r = conn.getresponse()
            raw = r.read()
            try:
                parsed = json.loads(raw) if raw else None
            except ValueError:
                parsed = None
            return r.status, parsed
        finally:
            conn.close()

    def create(self, name: str, body: dict) -> str:
        # the daemon's heaviest call (it lays out the container's root): as long as the others on a busy box
        status, data = self.request("POST", f"/containers/create?name={urllib.parse.quote(name)}", body,
                                    timeout=SLOW_CALL_S)
        note = (data or {}).get("message", "") if isinstance(data, dict) else ""
        if status == 404 and "no such image" in str(note).lower() and self.restore_names():
            # the sandbox's image lost its name (a prune by hand) while the stack still runs on it: named again
            status, data = self.request("POST", f"/containers/create?name={urllib.parse.quote(name)}", body,
                                        timeout=SLOW_CALL_S)
        if status != 201 or not isinstance(data, dict) or not data.get("Id"):
            note = (data or {}).get("message", "") if isinstance(data, dict) else ""
            raise RuntimeError(f"the sandbox could not be created ({status}) {note[:200]}")
        return data["Id"]

    def restore_names(self) -> list:
        """The names of this project's images given back to the images its containers run (scripts/image_names.py)."""
        try:
            import image_names
        except ImportError:
            return []
        return image_names.restore(self, self.project)

    def attach(self, cid: str) -> socket.socket:
        """The hijacked stream of the container's stdin and output (the secret goes in here)."""
        s = self._socket(SLOW_CALL_S)
        s.sendall((f"POST /containers/{cid}/attach?stream=1&stdin=1&stdout=1&stderr=1 HTTP/1.1\r\n"
                   "Host: docker\r\nConnection: Upgrade\r\nUpgrade: tcp\r\nContent-Length: 0\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(4096)
            if not chunk or len(head) > 65536:
                s.close()
                raise RuntimeError("the sandbox's stream could not be attached")
            head += chunk
        if head.split(b" ", 2)[1] not in (b"101", b"200"):
            s.close()
            raise RuntimeError("the sandbox's stream could not be attached")
        s.settimeout(None)
        return s

    def start(self, cid: str) -> None:
        status, _ = self.request("POST", f"/containers/{cid}/start", timeout=SLOW_CALL_S)
        if status not in (204, 304):
            raise RuntimeError(f"the sandbox could not be started ({status})")

    def wait(self, cid: str, timeout: float) -> int | None:
        status, data = self.request("POST", f"/containers/{cid}/wait", timeout=max(timeout, 1))
        return data.get("StatusCode") if status == 200 and isinstance(data, dict) else None

    def inspect_state(self, cid: str) -> dict:
        status, data = self.request("GET", f"/containers/{cid}/json", timeout=SLOW_CALL_S)
        return (data or {}).get("State") or {} if status == 200 and isinstance(data, dict) else {}

    def kill(self, cid: str) -> None:
        self.request("POST", f"/containers/{cid}/kill", timeout=SLOW_CALL_S)

    def remove(self, cid: str, attempts: int = 4) -> bool:
        """Force-remove a container (an id or a name), trying again when the daemon is too busy to answer in time.
        True once it is gone or on its way out (404, or 409 'removal already in progress')."""
        for _ in range(attempts):
            try:
                status, _ = self.request("DELETE", f"/containers/{cid}?force=1", timeout=SLOW_CALL_S)
            except (OSError, RuntimeError):
                continue
            if status in (200, 204, 404, 409):
                return True
        return False

    def leftovers(self) -> list[str]:
        labels = [CONNECTOR_LABEL] + ([f"{PROJECT_LABEL}={self.project}"] if self.project else [])
        flt = urllib.parse.quote(json.dumps({"label": labels}))
        status, data = self.request("GET", f"/containers/json?all=1&filters={flt}", timeout=SLOW_CALL_S)
        if status != 200 or not isinstance(data, list):
            return []
        return [c["Id"] for c in data if isinstance(c, dict) and c.get("Id")
                and CLEANUP_LABEL not in (c.get("Labels") if isinstance(c.get("Labels"), dict) else {})]

    def run_to_end(self, cid: str, secret_line: bytes, deadline: float) -> tuple[bool, int | None]:
        """Attach, start, write the secret to stdin and close it, then wait for the container to end.
        Returns (timed_out, exit code). The container's output is read and dropped: nothing here keeps it."""
        stream = self.attach(cid)
        try:
            self.start(cid)
            stream.sendall(secret_line)
            stream.shutdown(socket.SHUT_WR)
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    self.kill(cid)
                    return True, None
                ready, _, _ = select.select([stream], [], [], min(left, 5))
                if ready and not stream.recv(65536):
                    break
        finally:
            stream.close()
        return False, self.wait(cid, max(deadline - time.monotonic(), 5) + 5)


class Control:
    """cx-egress's control socket: JSON lines (grant, revoke, log)."""

    def __init__(self, path: str):
        self.path = path

    def call(self, msg: dict):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10)
        try:
            s.connect(self.path)
            s.sendall(json.dumps(msg).encode() + b"\n")
            line = b""
            while not line.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                line += chunk
        finally:
            s.close()
        return json.loads(line or b"null")

    def grant(self, token: str, domains: list[str], ttl: int) -> None:
        reply = self.call({"op": "grant", "token": token, "domains": domains, "ttl": ttl})
        if not isinstance(reply, dict) or reply.get("ok") is not True:
            raise RuntimeError("the egress proxy refused the run's domains")

    def revoke(self, token: str) -> None:
        with contextlib.suppress(OSError, ValueError):
            self.call({"op": "revoke", "token": token})

    def log(self, token: str) -> list:
        try:
            reply = self.call({"op": "log", "token": token})
        except (OSError, ValueError):
            return []
        return reply if isinstance(reply, list) else []


class _Pinned(http.client.HTTPSConnection):
    """HTTPS to one address we resolved and checked ourselves, with the host name as SNI and certificate check."""

    def __init__(self, host: str, addr: str, timeout: float):
        super().__init__(host, 443, timeout=timeout, context=ssl.create_default_context())
        self._addr = addr

    def connect(self):
        sock = socket.create_connection((self._addr, 443), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def post_form(url: str, form: dict, timeout: float = 30, *, stack_net: str = "10.213.7", refuse=(),
              resolve=None, connection=None) -> tuple[int, dict]:
    """POST a form to a token endpoint, as cx-egress would let a run reach it: https on 443 only, the name resolved
    once here, every answer public (not private, loopback, link-local, CGNAT, the stack's own or one of `refuse`),
    the first answer dialled with the name as SNI and the certificate checked, no redirects, answer capped.
    Returns (status, JSON object or {})."""
    rules = _egress_rules()
    u = urllib.parse.urlsplit(url)
    host = rules.host_name(u.hostname or "") if u.scheme == "https" and u.port in (None, 443) else None
    if host is None:
        raise OAuthError("The sign-in service is not one this connector may use.")
    try:
        addrs = list(dict.fromkeys((resolve or (lambda h: [i[4][0] for i in socket.getaddrinfo(
            h, 443, type=socket.SOCK_STREAM)]))(host)))
        stack = rules.stack_network(stack_net)
        nets = [ipaddress.ip_network(n, strict=False) for n in refuse]
    except (OSError, ValueError):
        raise OAuthError("The sign-in service could not be reached; try again in a moment.") from None
    if not addrs or any(rules.private_address(a, stack, nets) for a in addrs):
        raise OAuthError("The sign-in service is not one this connector may use.")
    conn = connection(host, addrs[0], timeout) if connection else _Pinned(host, addrs[0], timeout)
    try:
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        conn.request("POST", path, body=urllib.parse.urlencode(form).encode(),
                     headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json",
                              "User-Agent": "suslik-connectors"})
        r = conn.getresponse()
        status, raw = r.status, r.read(65537)
    except (OSError, ValueError, http.client.HTTPException):
        raise OAuthError("The sign-in service could not be reached; try again in a moment.") from None
    finally:
        conn.close()
    try:
        data = json.loads(raw[:65536])
    except ValueError:
        data = {}
    return status, data if isinstance(data, dict) else {}


@dataclasses.dataclass
class Env:
    """Everything a call reaches outside itself with, so tests can swap each piece."""
    paths: Paths
    docker: Docker | None = None
    control: Control | None = None
    vault: Vault | None = None
    post_form: object = None                    # tests replace the token call; None: post_form() under the stack's rules
    paused: object = None                       # source id -> paused in the apps?; None: scripts/sources.py's settings
    said: set = dataclasses.field(default_factory=set, repr=False)      # pauses already printed
    clock: object = dataclasses.field(default=time.time)
    slack: object = None                        # add-ons' Slack reader (scripts/addons.py Slack); None: Slack over HTTPS
    gmail: object = None                        # add-ons' Gmail (scripts/addons.py Gmail); None: the google-actions service
    pip: object = None                          # installs add-ons' libraries (scripts/addon_packages.py pip); None: from PyPI
    files: object = None                        # add-ons' storage folders (scripts/addons.py Files); None: the same service
    model: object = None                        # looks at their photos and videos (scripts/addon_look.py Claude); None: Claude

    def get_model(self):
        if self.model is None:
            import addon_look
            self.model = addon_look.Claude(self.paths)
        return self.model

    def exchange(self, url: str, form: dict) -> tuple[int, dict]:
        if self.post_form is not None:
            return self.post_form(url, form)
        return post_form(url, form, stack_net=self.paths.stack_net, refuse=self.paths.refuse)

    def get_docker(self) -> Docker:
        if self.docker is None:
            self.docker = Docker(self.paths.docker_host, self.paths.project)
        return self.docker

    def get_control(self) -> Control:
        if self.control is None:
            if not self.paths.control:
                raise RuntimeError("CX_CONTROL is not set: no egress proxy to ask")
            self.control = Control(self.paths.control)
        return self.control

    def get_vault(self) -> Vault:
        if self.vault is None:
            self.vault = Vault(self.paths.key, self.paths.root)
        return self.vault

    def secrets_env(self) -> dict[str, str]:
        values = {}
        try:
            text = Path(self.paths.secrets_env).read_text(encoding="utf-8")
        except OSError:
            return values
        for line in text.splitlines():
            key, eq, value = line.partition("=")
            if eq and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key.strip()):
                values[key.strip()] = value.strip().strip("'\"")
        return values


    def is_paused(self, cid: str) -> bool:
        """The owner paused this connector's sync in the apps (Memory page; scripts/sources.py). The source is the one
        its description names (`memory.source`), else "cx-<id>". A settings file that cannot be read pauses nothing."""
        source = source_of(catalog_definition(self.paths, cid) or {"id": cid})
        if self.paused is not None:
            return bool(self.paused(source))
        try:
            import sources
            ok, why = sources.allowed("backup", source)
        except Exception:  # noqa: BLE001
            return False
        if not ok and cid not in self.said:
            self.said.add(cid)
            print(f"connectors: {cid}: skipped, {why}")
        return not ok


def default_env() -> Env:
    return Env(Paths.from_env())


# ── files and locks ──────────────────────────────────────────────────────────────────────────────
@contextlib.contextmanager
def flocked(path: str, *, wait: bool, timeout: float = 0):
    """An exclusive flock on `path`. wait=False: Busy at once when held; else wait up to `timeout` seconds."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if not wait or time.monotonic() >= end:
                    raise Busy("another connector run is in progress") from None
                time.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def check_id(cid: str) -> str:
    if not isinstance(cid, str) or not ID_RE.fullmatch(cid):
        raise ValueError(f"not a connector id: {cid!r}")
    return cid


def prepare(cid: str, paths: Paths, *, sandbox: bool = True) -> str:
    """The connector's directory with state/ and out/ the sandbox's user can write. The parent stays 700:
    the sandbox is bind-mounted the two directories themselves and cannot reach anything beside them."""
    base = os.path.join(paths.root, check_id(cid))
    os.makedirs(base, mode=0o700, exist_ok=True)
    os.chmod(base, 0o700)
    for sub in ("state", "out"):
        d = os.path.join(base, sub)
        os.makedirs(d, exist_ok=True)
        os.chmod(d, 0o777)
    if sandbox:
        # out/ too: a store a host-mode run left there (Garmin's out/store.sqlite, 664 under the timer's umask) is
        # opened read-only by the sandbox's user and its first write fails "attempt to write a readonly database"
        for sub in ("state", "out"):
            open_to_sandbox(os.path.join(base, sub))
    return base


def open_to_sandbox(root: str) -> None:
    """What this side put under state/ or out/ (a moved or freshly signed-in session, a store a host-mode run
    wrote) must be readable and writable by the
    sandbox's user, as state/ itself is: directories 777, files 666, behind the 700 parent. Nothing is followed
    through a link, and what the sandbox owns (it cannot be changed from here) is left as it is."""
    def one(path: str, mode: int, is_dir: bool) -> bool:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_DIRECTORY if is_dir else 0))
        except OSError:
            return False
        try:
            st = os.fstat(fd)
            if st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) != mode:
                os.fchmod(fd, mode)
        except OSError:
            pass
        finally:
            os.close(fd)
        return True

    for d, subdirs, files in os.walk(root, followlinks=False):
        for name in subdirs:
            one(os.path.join(d, name), 0o777, True)
        for name in files:
            full = os.path.join(d, name)
            if stat.S_ISREG(os.lstat(full).st_mode):
                one(full, 0o666, False)


def open_engine(*roots: str) -> None:
    """The engine's own files, readable by the sandbox's user. An update run under umask 077 writes them owner-only, and
    then every run ends before its first line ("the run stopped unexpectedly"). Read is added and nothing else; a file
    that is not ours to change is left as it is. Nothing is followed through a link."""
    def one(path: str) -> None:
        with contextlib.suppress(OSError):
            st = os.lstat(path)
            need = 0o555 if stat.S_ISDIR(st.st_mode) else 0o444
            mode = stat.S_IMODE(st.st_mode)
            if not stat.S_ISLNK(st.st_mode) and mode & need != need:
                os.chmod(path, mode | need)

    for root in roots:
        one(root)
        for d, subdirs, files in os.walk(root, followlinks=False):
            for name in (*subdirs, *files):
                one(os.path.join(d, name))


class NotEngine(ValueError):
    """A description the engine does not run (no fetch or adapter facet): an extension of the one extension
    standard whose `on` lives beside the connectors' but whose runs are hosted elsewhere."""


def runs_in_engine(defn: dict) -> bool:
    """A connector the engine runs: kind fetch, with its fetch or its adapter, or an add-on with code of its own (run
    in the sandbox). An add-on made by a recipe runs where its recipe runs (the backup), never here."""
    if isinstance(defn.get("addon"), dict):
        return not defn["addon"].get("recipe")
    return defn.get("kind", "fetch") == "fetch" and ("fetch" in defn or "adapter" in defn)


def load_definition(cid: str, paths: Paths, *, sandbox: bool = True) -> dict:
    """The definition to run, checked. A custom connector's definition.json is the registry's; a catalog
    one is copied from the repository to definition.json (the file the sandbox mounts read-only), so the
    sandbox sees that one file and nothing else of the checkout besides the engine."""
    custom = cid.startswith(definition.CUSTOM_PREFIX)
    base = os.path.join(paths.root, check_id(cid))
    source = os.path.join(base, "definition.json") if custom else os.path.join(paths.catalog, cid, "connector.json")
    try:
        text = Path(source).read_text(encoding="utf-8")
    except OSError:
        raise ValueError(f"{cid} {'has no definition' if custom else 'is not in the catalog'}") from None
    try:
        defn = definition.load(text, custom=custom)
    except (ValueError, definition.Invalid) as e:
        raise ValueError(f"{cid}'s definition is refused: {str(e)[:200]}") from None
    if not runs_in_engine(defn):
        raise NotEngine(f"{cid} is not run by the engine")
    prepare(cid, paths, sandbox=sandbox)
    if not custom and defn.get("adapter"):
        _copy_modules(os.path.join(paths.catalog, cid), base, modules(cid, defn))
    if not custom:
        target = Path(base) / "definition.json"
        with contextlib.suppress(OSError):
            if target.read_text(encoding="utf-8") == text:
                return defn if defn.get("id") == cid else _wrong_id(cid)
        out.write_text(target, text)
    return defn if defn.get("id") == cid else _wrong_id(cid)


def _copy_modules(source: str, base: str, names: list[str]) -> None:
    """A catalog connector's Python modules (its adapter and what that imports, a link to a file elsewhere in the
    checkout among them) as plain files beside its definition: the sandbox is shown these and no other file."""
    for name in names:
        path = os.path.join(source, name)
        if not MODULE_RE.fullmatch(name) or not os.path.isfile(path) or os.path.getsize(path) > MODULE_MAX:
            raise ValueError(f"the connector's module {name} is missing or too large")
        target = Path(base) / name
        text = Path(path).read_text(encoding="utf-8")
        with contextlib.suppress(OSError):
            if target.read_text(encoding="utf-8") == text:
                continue
        out.write_text(target, text)


def _wrong_id(cid: str):
    raise ValueError(f"{cid}'s definition names another connector")


def clear_status(path: str) -> None:
    """Before a run: no status.json left from an earlier one, and nothing that is not a plain file in its place
    (a link, a directory, a FIFO a reader would block on). A leftover is removed; what cannot be removed is renamed."""
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        return
    if stat.S_ISREG(mode):
        with contextlib.suppress(OSError):
            os.unlink(path)
        return
    try:
        os.rename(path, f"{path}.refused-{secrets.token_hex(4)}")
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(path)


def read_status(path: str) -> dict | None:
    """status.json as the sandbox left it: a plain file (never through a link, never a FIFO or device), small, and
    only the keys we know."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            clear_status(path)
            return None
        with os.fdopen(fd, "rb") as f:
            raw = f.read(65537)
        data = json.loads(raw[:65536])
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {k: data[k] for k, t in STATUS_KEYS.items() if isinstance(data.get(k), t) and not isinstance(data.get(k), bool)}


def hosts_of(requests: list) -> dict:
    """The proxy's log as `{host: {requests, bytes, refused}}`: what the apps show as "3 requests to ..."."""
    hosts: dict[str, dict] = {}
    for e in requests:
        if not isinstance(e, dict) or not isinstance(e.get("host"), str):
            continue
        h = hosts.setdefault(e["host"] or "-", {"requests": 0, "bytes": 0, "refused": 0})
        h["requests"] += 1
        h["bytes"] += e.get("bytes") if isinstance(e.get("bytes"), int) else 0
        h["refused"] += 0 if e.get("ok") else 1
    return hosts


def write_status(base: str, result: str, requests: list, *, kept: dict | None = None, at: str = "") -> None:
    """status.json as the orchestrator vouches for it: `at` is when this run started by our own clock (never the
    sandbox's), `hosts` is what cx-egress logged."""
    status = dict(kept or {})
    if not kept:
        status = {"result": result, "requests": len(requests), "items": 0, "episodes": 0, "ready": 0}
    status["at"] = at or out.iso(out.utc_now())
    status["hosts"] = hosts_of(requests)
    out.write_json(Path(base) / "out" / "status.json", status)


# ── one run ──────────────────────────────────────────────────────────────────────────────────────
def secret_line(cid: str, defn: dict, env: Env) -> bytes:
    """The connector's one secret as the JSON line the engine reads on stdin; an empty line when it has none."""
    kinds = {a["kind"] for a in defn.get("auth", [])}
    if "oauth2" in kinds and not cid.startswith(definition.CUSTOM_PREFIX) and env.get_vault().open(cid, "access_token") is not None:
        return json.dumps({"access_token": access_token(cid, env=env)}).encode() + b"\n"
    if "token" in kinds:
        token = env.get_vault().open(cid, "token")
        if token is not None:
            return json.dumps({"token": token.decode("utf-8")}).encode() + b"\n"
    return b"\n"                  # a form's login is not opened here: the connector signs in from its saved session


def login_line(cid: str, defn: dict, env: Env) -> bytes | None:
    """The sealed form login as the JSON line a connector signs in with, or None when the vault holds none. Opened
    only after a run found its saved session rejected (spec §7)."""
    names = [f["name"] for a in defn.get("auth", []) if a["kind"] == "form" for f in a["fields"]]
    vault = env.get_vault()
    values = {n: vault.open(cid, n) for n in names}
    if not names or any(v is None for v in values.values()):
        return None
    return json.dumps({n: v.decode("utf-8") for n, v in values.items()}).encode() + b"\n"


def _stopped_result(timed_out: bool, started: bool, state: dict) -> str:
    if not started:
        return "failed: the run could not be started"
    if timed_out:
        return "failed: the run took longer than ten minutes and was stopped"
    if state.get("OOMKilled"):
        return "failed: the run used more memory than it is allowed and was stopped"
    return "failed: the run stopped unexpectedly"


def run(cid: str, *, reason: str = "manual", env: Env | None = None, wait: bool = True) -> RunResult:
    """Run one connector in a fresh sandbox, one at a time (Busy when `wait` is false and one is running)."""
    env = env or default_env()
    paths = env.paths
    with flocked(os.path.join(paths.root, ".run.lock"), wait=wait, timeout=TIMEOUT_S + 120):
        return _run_locked(cid, reason, env)


def _sandbox_run(cid: str, defn: dict, env: Env, line: bytes, status_path: str) -> tuple[bool, int | None, list, dict, bool]:
    """One container, start to finish: (timed out, exit code, what cx-egress logged, the container's final state,
    whether it was created). The secret `line` goes to its stdin and nowhere else."""
    paths = env.paths
    docker, control = env.get_docker(), env.get_control()
    open_engine(paths.engine, paths.schema)
    clear_status(status_path)                           # so a status found afterwards is this run's
    run_no = int(time.time() * 1000)                    # unique under the lock; names the container
    token = secrets.token_urlsafe(32)
    body = spec(cid, defn, run_no, paths, token=token)
    name = f"cx-run-{cid}-{run_no}"
    container, timed_out, code, requests, state_info, why = None, False, None, [], {}, ""
    try:
        if defn.get("domains"):                 # an add-on that names no host gets no grant at all: it reaches nothing
            control.grant(token, defn["domains"], GRANT_TTL_S)
        container = docker.create(name, body)
        timed_out, code = docker.run_to_end(container, line, time.monotonic() + TIMEOUT_S)
    except (RuntimeError, OSError) as e:
        import addons
        why = addons.reason(e)
        print(f"connectors: {cid}: the run could not be started or followed: {why}", file=sys.stderr)
        code = None
    finally:
        line = b""
        try:
            if container:
                with contextlib.suppress(OSError, RuntimeError):
                    state_info = docker.inspect_state(container)
            # whatever went wrong above (a timeout, a busy daemon, a dropped stream), the container does not outlive the run
            docker.remove(container or name)
        finally:
            with contextlib.suppress(OSError, RuntimeError):
                requests = control.log(token)
            with contextlib.suppress(OSError, RuntimeError):
                control.revoke(token)
    return timed_out, code, requests, {**state_info, **({"why": why} if why else {})}, container is not None


def _run_locked(cid: str, reason: str, env: Env) -> RunResult:
    paths = env.paths
    defn = load_definition(cid, paths)
    if isinstance(defn.get("addon"), dict):
        return _addon_locked(cid, defn, reason, env)
    base = os.path.join(paths.root, cid)
    status_path = os.path.join(base, "out", "status.json")
    docker = env.get_docker()
    env.get_control()
    started = time.time()
    at = out.iso(dt.datetime.fromtimestamp(started, dt.timezone.utc))
    clear_status(status_path)
    for leftover in docker.leftovers():                 # a crashed run's container; we hold the lock, so none is live
        docker.remove(leftover)
    if defn.get("transform") and not os.path.isfile(os.path.join(base, "transform.py")):
        write_status(base, "failed: the connector's script is missing", [], at=at)
        return RunResult("failed")
    try:
        line = secret_line(cid, defn, env)
    except NeedsSignin as e:
        write_status(base, f"needs_signin: {e.sentence.rstrip('.')}", [], at=at)
        return RunResult("needs_signin")
    except OAuthError as e:
        write_status(base, f"failed: {e.sentence.rstrip('.')}", [], at=at)
        return RunResult("failed")
    except VaultError:
        write_status(base, "failed: the saved sign-in cannot be opened", [], at=at)
        return RunResult("failed")
    published = defn.get("publish")
    seen = hand_in_store(paths, base, defn) if published else None
    timed_out, code, requests, state_info, created = _sandbox_run(cid, defn, env, line, status_path)
    line = b""
    if code == 3 and defn.get("adapter") and not timed_out and not signin_blocked(base):
        # the saved session was rejected: only now is the sealed login opened, and a second run is made with it
        try:
            line = login_line(cid, defn, env) or b""
        except VaultError:
            line = b""
        if line:
            timed_out, code, more, state_info, created = _sandbox_run(cid, defn, env, line, status_path)
            requests += more
            line = b""
            if code == 3:
                block_signin(base)
    kept = read_status(status_path)
    if timed_out or code not in (0, 1, 3) or not kept or "result" not in kept:
        write_status(base, _stopped_result(timed_out, created, state_info), requests, at=at)
        result = RunResult("timeout" if timed_out else "failed", 0, requests)
    else:
        write_status(base, "", requests, kept=kept, at=at)
        state = {0: "ok", 1: "failed", 3: "needs_signin"}[code]
        n = kept.get("episodes")
        counted = isinstance(n, int) and not isinstance(n, bool) and n >= 0
        result = RunResult(state, n if counted else 0, requests, counted=counted)
    if published:
        publish_store(paths, base, result.state, read_status(status_path), seen, defn)
    return result


def _packages(base: str, defn: dict, env: Env) -> None:
    import addon_packages
    import addons
    try:
        addon_packages.ensure(base, defn["addon"].get("packages", []), **({"install": env.pip} if env.pip else {}))
    except addon_packages.Refused as e:
        raise addons.Refused(e.sentence) from None


def _addon_locked(cid: str, defn: dict, reason: str, env: Env) -> RunResult:
    """One run of an add-on (scripts/addons.py): its inputs read here, its step in the sandbox with nothing but those
    (and, only when it names hosts, a grant and its key), then, if it is still on, its notes and messages written here
    from a walk of what it left that follows no link. Its record of runs is ours (addon-run.json), not the sandbox's."""
    import addons
    paths = env.paths
    base = os.path.join(paths.root, cid)
    started = env.clock()
    rec = {"at": int(started), "ok": False, "did": "", "why": "", "reason": str(reason)[:20],
           "digest": addons.digest_in(base)}
    status_path = os.path.join(base, "out", "status.json")
    try:
        docker = env.get_docker()
        for leftover in docker.leftovers():
            docker.remove(leftover)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(os.path.join(base, "out", "addon.json"))
        note = addons.build_inputs(cid, defn, base, vault=paths.setting("VAULT_HOST_DIR"),
                                   slack_dir=os.path.join(os.path.dirname(paths.root), "slack"), slack=env.slack,
                                   gmail=env.gmail, files=env.files, model=env.get_model(),
                                   now=dt.datetime.fromtimestamp(started, dt.timezone.utc))
        if not os.path.isfile(os.path.join(base, "addon.py")):
            raise addons.Refused("The add-on's code is missing.")
        _packages(base, defn, env)
        line = secret_line(cid, defn, env) if defn.get("domains") else b"\n"
        timed_out, code, requests, state_info, created = _sandbox_run(cid, defn, env, line, status_path)
        line = b""
        if timed_out or code != 0:
            kept = read_status(status_path) or {}
            said = str(kept.get("result") or "")
            why = said.split(":", 1)[1].strip() if said.startswith("failed:") and not timed_out else \
                _stopped_result(timed_out, created, state_info).split(":", 1)[1].strip()
            if state_info.get("why"):                  # the sandbox itself, not the add-on: the assistant is told what
                rec["error"] = state_info["why"]
            raise addons.Refused(why[:1].upper() + why[1:] + ("" if why.endswith(".") else "."))
        report = out.read_json(Path(base) / "out" / "addon.json", {})
        if not os.path.isfile(os.path.join(base, "on")):
            raise addons.Refused("It was paused while it ran, so nothing was written.")
        # forwards first: a run the day's cap pauses writes nothing else, and its emails come again when he turns it on
        asked = report.get("forwards") if isinstance(report.get("forwards"), list) else []
        fwd = addons.forward_mail(cid, defn, base, asked[:100], env.clock(), gmail=env.gmail)
        if fwd["paused"]:
            raise addons.Refused(f"Paused after forwarding {fwd['forwarded']} emails: it reached its limit for the day.")
        notes = addons.walk_out(os.path.join(base, "out", "addon"))
        wrote = addons.write_notes(cid, defn, base, paths.setting("VAULT_HOST_DIR") or "", notes) if notes else \
            {"wrote": 0, "kept": 0, "unchanged": 0}
        sent = addons.queue_messages(cid, defn, base, report.get("messages") if isinstance(report.get("messages"), list) else [],
                                     env.clock())
        addons.commit_cursors(base)
        did = str(report.get("did") or "")[:200] or f"Wrote {wrote['wrote']} notes."
        if fwd["forwarded"] or fwd["refused"]:
            did += f" Forwarded {fwd['forwarded']} email{'s' if fwd['forwarded'] != 1 else ''}."
            if fwd["refused"]:
                did += f" {fwd['refused']} could not be forwarded (Gmail refused them)."
        if wrote["kept"]:
            did += f" {wrote['kept']} note{'s' if wrote['kept'] != 1 else ''} you changed were left as you made them."
        if note:
            did += " " + note
        rec.update(ok=True, did=did, wrote=wrote["wrote"], sent=sent, forwarded=fwd["forwarded"],
                   counts={k: v for k, v in (report.get("counts") or {}).items() if isinstance(v, int)})
        result = RunResult("ok", 0, requests, counted=True)
    except addons.Refused as e:
        addons.drop_cursors(base)
        rec["why"] = e.sentence
        result = RunResult("failed")
    except (Exception, SystemExit) as e:                        # noqa: BLE001 - said below, whatever it was
        addons.drop_cursors(base)
        rec["why"] = f"The run stopped on an unexpected {e.__class__.__name__}."
        rec["error"] = addons.reason(e)
        print(f"connectors: {cid}: the run stopped on {rec['error']}", file=sys.stderr)
        result = RunResult("failed")
    finally:
        addons.drop_files(base)
    rec["seconds"] = int(env.clock() - started)
    addons.record_run(base, rec)
    write_status(base, "ok" if rec["ok"] else f"failed: {rec['why'].rstrip('.')}", result.requests,
                 at=out.iso(dt.datetime.fromtimestamp(started, dt.timezone.utc)))
    return result


def proof(pid: str, defn: dict, files: dict, *, env: Env | None = None) -> dict:
    """The proof of a proposed add-on (scripts/addons.py): its tests and a trial on its samples, in a sandbox of its own
    (connectors/proof-<proposal>/: its files, the samples as /in, an empty state), with no grant and no key, under the
    run lock. The trial's notes are listed here from a walk of what it left, never from what it says it wrote."""
    import addons
    env = env or default_env()
    paths = env.paths
    cid = check_id(addons.PROOF_PREFIX + pid)
    result = {"state": "failed", "tests": {"passed": 0, "failed": 0, "names": [], "failure": ""},
              "dryRun": {"ok": False, "did": "", "files": [], "count": 0, "messages": 0, "forwards": 0, "why": ""},
              "at": int(env.clock())}
    with flocked(os.path.join(paths.root, ".run.lock"), wait=True, timeout=TIMEOUT_S + 120):
        base = prepare(cid, paths)
        try:
            out.write_text(Path(base) / "definition.json", json.dumps(defn))
            addons.write_files(base, files)
            addons.fresh_dir(os.path.join(base, "in"))
            for name, text in files.items():
                if name.startswith("samples/"):
                    out.write_text(Path(base) / "in" / os.path.basename(name), text)
            os.chmod(os.path.join(base, "in"), 0o755)
            try:
                _packages(base, defn, env)
            except addons.Refused as e:
                result["tests"]["failure"] = e.sentence
                print(f"connectors: proof of {pid}: {e.sentence}", file=sys.stderr)
                return result
            open_engine(paths.engine, paths.schema)
            body_defn = dict(defn, domains=[])            # a proof reaches nothing
            status_path = os.path.join(base, "out", "status.json")
            docker, control = env.get_docker(), env.get_control()
            token = secrets.token_urlsafe(32)
            body = spec(cid, body_defn, int(time.time() * 1000), paths, token=token, proof=True)
            container, timed_out, code, state_info = None, False, None, {}
            try:
                container = docker.create(f"cx-run-{cid}-{int(time.time() * 1000)}", body)
                timed_out, code = docker.run_to_end(container, b"\n", time.monotonic() + TIMEOUT_S)
            finally:
                with contextlib.suppress(OSError, RuntimeError):
                    state_info = docker.inspect_state(container) if container else {}
                with contextlib.suppress(OSError, RuntimeError):
                    docker.remove(container) if container else None
            got = out.read_json(Path(base) / "out" / "proof.json", {})
            if timed_out or code != 0 or not got:
                said = str((read_status(status_path) or {}).get("result") or "")
                why = said if code == 1 and said.startswith("failed:") else _stopped_result(timed_out, True, state_info)
                result["tests"]["failure"] = (f"The tests did not finish: {why.split(':', 1)[1].strip()}"
                                              f"{'' if code is None else f' (exit code {code})'}.")
                print(f"connectors: proof of {pid}: {result['tests']['failure']}", file=sys.stderr)
            else:
                t, d = got.get("tests") or {}, got.get("dryRun") or {}
                result["tests"] = {"passed": int(t.get("passed") or 0), "failed": int(t.get("failed") or 0),
                                   "names": [str(n)[:80] for n in (t.get("names") or [])][:50],
                                   "failure": str(t.get("failure") or "")[:400]}
                result["dryRun"].update(ok=bool(d.get("ok")), did=str(d.get("did") or "")[:200],
                                        messages=int(d.get("messages") or 0), why=str(d.get("why") or "")[:300],
                                        message=str(d.get("message") or "")[:400],
                                        forwards=int(d.get("forwards") or 0))
                try:
                    notes = addons.walk_out(os.path.join(base, "out", "addon"))
                    folder = addons.vault_folder(defn)
                    result["dryRun"]["files"] = [f"{addons.ADDONS_FOLDER}/{folder}/{p}" for p in sorted(notes)[:5]]
                    result["dryRun"]["count"] = len(notes)
                    first = min(notes, key=lambda p: (p.lower().endswith(".json"), p), default=None)     # a note reads better than data
                    result["dryRun"]["sample"] = addons.defuse(notes[first].decode("utf-8", "replace"))[:1500] if first else ""
                except addons.Refused as e:
                    result["dryRun"].update(ok=False, why=e.sentence)
                passed = result["tests"]["passed"] > 0 and not result["tests"]["failed"] and not result["tests"]["failure"]
                result["state"] = "passed" if passed and result["dryRun"]["ok"] else "failed"
        finally:
            try:
                _clean_dir_in_sandbox(cid, env)
            except (Exception, SystemExit) as e:                # noqa: BLE001 - what the tests said stands; the next proof has its own directory
                print(f"connectors: proof of {pid}: its directory was not emptied: {addons.reason(e)}", file=sys.stderr)
            finally:
                shutil.rmtree(base, ignore_errors=True)
    return result


def _clean_dir_in_sandbox(cid: str, env: Env) -> None:
    """What a sandbox wrote under state/ and out/ belongs to nobody we are: a tiny container like a run's empties them."""
    base = os.path.join(env.paths.root, cid)
    if not any(os.path.isdir(os.path.join(base, d)) and os.listdir(os.path.join(base, d)) for d in ("state", "out")):
        return
    body = spec(cid, {"domains": []}, 0, env.paths)
    body["Cmd"] = ["sh", "-c", "rm -rf /state/* /state/.[!.]* /out/* /out/.[!.]*"]
    body["HostConfig"]["Binds"] = [f"{base}/state:/state:rw", f"{base}/out:/out:rw"]
    body["Env"] = ["HOME=/tmp"]
    body["Labels"] = {**body["Labels"], CLEANUP_LABEL: cid}
    docker = env.get_docker()
    container = docker.create(f"cx-clean-{cid}-{int(time.time() * 1000)}", body)
    try:
        docker.run_to_end(container, b"", time.monotonic() + 60)
    finally:
        with contextlib.suppress(OSError, RuntimeError):
            docker.remove(container)


BLOCK = "needs-signin"


def signin_blocked(base: str) -> bool:
    """A password sign-in ended asking for something only the owner can give (Garmin's emailed code). Until the apps
    sign in again, no run opens the sealed password: each try would email another code and risk locking the account.
    Runs from the saved session go on."""
    return os.path.lexists(os.path.join(base, BLOCK))


def block_signin(base: str) -> None:
    with contextlib.suppress(OSError):
        os.close(os.open(os.path.join(base, BLOCK), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))


# ── a connector's published store (spec §4.6: `publish`) ──────────────────────────────────────────
def source_of(defn: dict) -> str:
    """The memory source of a description: the one it names (`memory.source`, for a source that was there before the
    framework), else cx-<id>."""
    source = (defn.get("memory") or {}).get("source")
    return source if isinstance(source, str) and source else f"cx-{defn['id']}"


def catalog_definition(paths: Paths, cid: str) -> dict | None:
    """The catalog's description of `cid`, read as JSON (checked elsewhere, when it is loaded to run); None when there
    is none or it cannot be read."""
    if not ID_RE.fullmatch(cid):
        return None
    try:
        d = json.loads(Path(paths.catalog, cid, "connector.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("id") == cid else None


def _targets(paths: Paths, base: str, defn: dict | None) -> list[tuple[str, str]]:
    """[(file in out/, the file it is published as)] for each `publish` entry whose directory this host knows. The
    published name is the connector's id with the extension of the file in out/."""
    cid = os.path.basename(base)
    defn = defn if defn is not None else catalog_definition(paths, cid)
    out_files = []
    for entry in (defn or {}).get("publish") or []:
        directory = paths.place(entry.get("to"))
        if directory:
            out_files.append((entry["from"], os.path.join(directory, cid + os.path.splitext(entry["from"])[1])))
    return out_files


def _copy_file(src: str, dst: str, mode: int) -> os.stat_result | None:
    """The bytes of a regular file (opened without following a link, at most STORE_MAX) into `dst`, written beside it
    and renamed over; None when `src` is not such a file. Nothing here reads what the bytes mean."""
    try:
        fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > STORE_MAX:
            return None
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = f"{dst}.{secrets.token_hex(4)}.tmp"
        tfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
        try:
            with os.fdopen(tfd, "wb") as t:
                remaining = STORE_MAX
                while remaining > 0:
                    chunk = f.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    t.write(chunk)
                    remaining -= len(chunk)
                t.flush()
                os.fchmod(t.fileno(), mode)
                os.fsync(t.fileno())
            os.replace(tmp, dst)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    return st


def _change_counter(path: str) -> int | None:
    """SQLite's file change counter (header bytes 24-27, raised by every write outside WAL mode), or None."""
    try:
        with open(path, "rb") as f:
            f.seek(24)
            b = f.read(4)
    except OSError:
        return None
    return int.from_bytes(b, "big") if len(b) == 4 else None


def hand_in_store(paths: Paths, base: str, defn: dict | None = None) -> tuple | None:
    """Before a run: the reader's last published store as state/host.sqlite, which the adapter takes the reader's notes
    and saved reports from. Returns what identifies that file (to see whether the reader wrote during the run): its
    inode, size and time, and its change counter, since a write of the same size within one tick of the file
    system's clock leaves the other three as they were."""
    targets = _targets(paths, base, defn)
    if not targets:
        return None
    src, dst = targets[0][1], os.path.join(base, "state", "host.sqlite")
    counter = _change_counter(src)
    st = _copy_file(src, dst, 0o644)
    if st is None:
        with contextlib.suppress(OSError):
            os.unlink(dst)
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns, counter)


def publish_store(paths: Paths, base: str, state: str, status: dict | None, seen: tuple | None,
                  defn: dict | None = None) -> None:
    """After a run of a connector that publishes: out/<from> becomes the reader's file (when the run was good and the
    reader did not write to its copy meanwhile: the next run takes that up first), and sync-status.json, the file the
    reader and the apps read, says how it went."""
    targets = _targets(paths, base, defn)
    if not targets:
        return
    directory = os.path.dirname(targets[0][1])
    target = targets[0][1]
    if state == "ok":
        try:
            now = os.stat(target)
            current = (now.st_ino, now.st_size, now.st_mtime_ns, _change_counter(target))
            mode = stat.S_IMODE(now.st_mode)
        except OSError:
            current, mode = None, 0o644
        if current == seen:
            with contextlib.suppress(OSError):
                _copy_file(os.path.join(base, "out", targets[0][0]), target, mode)
    path = os.path.join(directory, "sync-status.json")
    prev = {}
    with contextlib.suppress(OSError, ValueError):
        prev = json.loads(Path(path).read_text(encoding="utf-8"))
    now_s = dt.datetime.now().isoformat(timespec="seconds")
    result = str((status or {}).get("result") or f"failed: {state}")
    ok = state == "ok"
    with contextlib.suppress(OSError):
        out.write_json(Path(path), {"at": now_s, "result": result, "last_ok": now_s if ok else prev.get("last_ok")})


# ── the schedule ─────────────────────────────────────────────────────────────────────────────────
def shortest_every_minutes(defn: dict) -> int:
    values = [definition._every_minutes(f["every"]) for f in defn.get("fetch", []) if "every" in f]
    values = [v for v in values if v]
    return min(values) if values else definition.EVERY_MIN_MINUTES


def due(cid: str, defn: dict, paths: Paths, now: dt.datetime) -> bool:
    """Has the shortest `every` passed since the last run started? An `at` that cannot be read (or is naive: UTC)
    counts as never run. An add-on is due by its own schedule (scripts/addons.py), from its own record of runs."""
    if isinstance(defn.get("addon"), dict):
        import addons
        return addons.due(defn, addons.last_started(os.path.join(paths.root, cid)), now)
    status = read_status(os.path.join(paths.root, cid, "out", "status.json"))
    try:
        last = dt.datetime.fromisoformat(str((status or {}).get("at", "")).replace("Z", "+00:00"))
        if last.tzinfo is None:
            last = last.replace(tzinfo=dt.timezone.utc)
        return now - last >= dt.timedelta(minutes=shortest_every_minutes(defn))
    except (ValueError, TypeError, OverflowError):
        return True


def tick(env: Env | None = None, now: dt.datetime | None = None) -> list[tuple[str, RunResult]]:
    """Run each connector that is on (a file `on` in its directory; the registry writes it) and due, one at a
    time. A run already in progress ends the tick: the next one picks the rest up. One connector failing, however
    it fails, never stops the others: the id and the exception's class are logged, nothing else."""
    env = env or default_env()
    now = now or out.utc_now()
    done = []
    whole = True                                # every due connector ran to an end that said how many it fetched
    try:
        names = set(os.listdir(env.paths.root))
    except OSError:
        names = set()
    legacy = old_login(env.paths)
    names.update(legacy)                        # the old layout's login: its first run here moves it into the vault
    for cid in sorted(names):
        try:
            if not ID_RE.fullmatch(cid) or not (os.path.isfile(os.path.join(env.paths.root, cid, "on"))
                                                or cid in legacy):
                continue
            defn = load_definition(cid, env.paths)
            if not due(cid, defn, env.paths, now) or (not defn.get("addon") and env.is_paused(cid)):
                continue
            result = run_published(env, cid) if defn.get("publish") else run(cid, reason="schedule", env=env, wait=False)
            if result is None:
                continue
        except Busy:
            whole = False
            break
        except NotEngine:
            continue                            # an extension switched on in the registry: its runs are not ours
        except ValueError as e:
            print(f"connectors: {cid}: skipped, {e}", file=sys.stderr)
            whole = False
            continue
        except Exception as e:                                  # noqa: BLE001
            print(f"connectors: {cid}: failed with {e.__class__.__name__}", file=sys.stderr)
            whole = False
            continue
        done.append((cid, result))
        whole = whole and result.state == "ok" and result.counted
        print(f"connectors: {cid}: {result.state}, {result.episodes} new episode(s)")
    write_registry(env)
    if whole:       # what the tick fetched, for a run asked for now (scripts/action_outcome.py); else it says nothing
        print(f"RESULT {sum(r.episodes for _, r in done)} item")
    return done


FAST_TICK_S = 2                                # how often `fast` looks for a due add-on


def is_fast(defn: dict) -> bool:
    """An add-on that may run more often than the 5-minute tick: an `every` under 5 minutes (only one that reads
    only mail may: connectors/engine/definition.py)."""
    s = (defn.get("addon") or {}).get("schedule") or {}
    return "every" in s and (definition.addon_every_seconds(s["every"]) or 3600) < 300


def fast(seconds: float = 50, env: Env | None = None, sleep=time.sleep) -> list[tuple[str, RunResult]]:
    """For `seconds`, run each fast add-on that is on as soon as it is due (`tick` on the command line, the `connectors`
    job every minute, runs this after the tick; with no fast add-on on it returns at once). The tick runs them too; whichever comes first runs it, the other finds it not due. A run already
    in progress (any connector's) is waited out, not queued."""
    env = env or default_env()
    end = time.monotonic() + seconds
    done = []
    while any_fast_on(env):
        try:
            names = sorted(os.listdir(env.paths.root))
        except OSError:
            names = []
        now = out.utc_now()
        for cid in names:
            if time.monotonic() >= end:
                break
            try:
                if not ID_RE.fullmatch(cid) or not cid.startswith("my-") or not os.path.isfile(os.path.join(env.paths.root, cid, "on")):
                    continue
                defn = load_definition(cid, env.paths)
                if not is_fast(defn) or not due(cid, defn, env.paths, now):
                    continue
                result = run(cid, reason="schedule", env=env, wait=False)
            except Busy:
                break
            except (NotEngine, ValueError):
                continue
            except Exception as e:                              # noqa: BLE001
                print(f"connectors: {cid}: failed with {e.__class__.__name__}", file=sys.stderr)
                continue
            done.append((cid, result))
            print(f"connectors: {cid}: {result.state}")
        if time.monotonic() + FAST_TICK_S >= end:
            return done
        sleep(FAST_TICK_S)
    return done


def any_fast_on(env: Env) -> bool:
    """Whether one of his add-ons that is on runs faster than the tick (nothing to wait for otherwise)."""
    try:
        names = os.listdir(env.paths.root)
    except OSError:
        return False
    for cid in names:
        if ID_RE.fullmatch(cid) and cid.startswith("my-") and os.path.isfile(os.path.join(env.paths.root, cid, "on")):
            with contextlib.suppress(Exception):
                if is_fast(load_definition(cid, env.paths)):
                    return True
    return False


def write_registry(env: Env) -> None:
    """registry.json beside the connectors, for the feeder, the sources page and the memory import (a switch the owner
    flipped in the apps shows up here at the next tick at the latest). Never stops a tick. The platform's parts and
    the destinations are read beside the catalog. The scheduler does not know MODULES (modules=None), so it never
    seeds a legacy extension's on-state, and it never switches anything (switch=None): the connector service does."""
    try:
        import connectors_registry
        connectors_registry.Registry(env.paths.root, env.paths.catalog, env=env, modules=None, switch=None,
                                     fragments_file=connectors_registry.fragments_file(os.environ, env.paths.repo)
                                     ).write_registry_json()
    except Exception as e:                                      # noqa: BLE001
        print(f"connectors: registry.json not written ({e.__class__.__name__})", file=sys.stderr)


def old_login(paths: Paths) -> list[str]:
    """The ids of the catalog connectors that publish a store and whose old layout's plain login file is still there
    (the migration is pending); [] when there are none."""
    try:
        names = sorted(os.listdir(paths.catalog))
    except OSError:
        return []
    return [cid for cid in names
            if (catalog_definition(paths, cid) or {}).get("publish")
            and os.path.exists(os.path.join(os.path.dirname(paths.root), cid, "credentials.json"))]


def run_published(env: Env, cid: str) -> "RunResult | None":
    """The scheduled run of a connector with a skill store (`publish`): under the old sync's lock, the migration of the
    plain login if it is pending, then the run (scripts/garmin_run.py). None when another sync holds the lock."""
    import garmin_run
    return garmin_run.run_once(env, os.path.join(os.path.dirname(env.paths.root), cid), wait=False, cid=cid)


# ── OAuth (spec §7) ──────────────────────────────────────────────────────────────────────────────
CLIENT_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,60}_CLIENT_(?:ID|SECRET)")


def _oauth_entry(cid: str, env: Env) -> tuple[dict, dict]:
    """The catalog definition's OAuth sign-in. A custom connector never signs in this way: its definition is the
    owner's or the assistant's text, and the client keys it would name are Secrets keys."""
    if cid.startswith(definition.CUSTOM_PREFIX):
        raise OAuthError("Your own connectors paste a token; only the catalog's connectors sign in with OAuth.")
    defn = load_definition(cid, env.paths)
    for a in defn["auth"]:
        if a["kind"] == "oauth2":
            return defn, a
    raise OAuthError(f"{defn['title']} does not sign in with OAuth.")


def _client(entry: dict, env: Env) -> tuple[str, str | None]:
    keys = entry.get("clientKeys") or {}
    names = [keys.get("id", ""), keys.get("secret", "")] if keys.get("secret") else [keys.get("id", "")]
    if not all(isinstance(n, str) and CLIENT_KEY.fullmatch(n) for n in names):
        raise OAuthError("This connector names a client key that is not an OAuth client id or secret.")
    values = {n: v for n, v in env.secrets_env().items() if n in names}     # nothing else of secrets.env is read on
    client_id = values.get(keys.get("id", ""), "")
    if not client_id:
        raise OAuthError(f"Add {keys.get('id', 'the client id')} in Settings ▸ Secrets first.")
    return client_id, values.get(keys.get("secret", "")) or None


def _pending_path(cid: str, env: Env) -> str:
    return os.path.join(env.paths.root, cid, "oauth-pending.json")


def _read_pending(cid: str, env: Env) -> dict:
    try:
        data = json.loads(Path(_pending_path(cid, env)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_pending(cid: str, env: Env, pending: dict) -> None:
    path = _pending_path(cid, env)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(pending, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _oauth_lock(env: Env):
    return flocked(os.path.join(env.paths.root, ".oauth.lock"), wait=True, timeout=60)


def oauth_start(cid: str, device_id: str, redirect: str, *, env: Env | None = None) -> str:
    """The authorize address to send the owner to. The state is bound to `device_id` and lives ten minutes;
    only the PKCE verifier is kept (mode 600), never a token."""
    env = env or default_env()
    defn, entry = _oauth_entry(cid, env)
    if not isinstance(device_id, str) or not device_id or len(device_id) > 200:
        raise OAuthError("Sign-in must start from a paired device.")
    r = urllib.parse.urlsplit(redirect if isinstance(redirect, str) else "")
    if r.scheme not in ("https", "http") or not r.netloc or len(redirect) > 500 or r.fragment:
        raise OAuthError("The redirect address is not usable.")
    client_id, _ = _client(entry, env)
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    now = env.clock()
    with _oauth_lock(env):
        pending = {s: p for s, p in _read_pending(cid, env).items()
                   if isinstance(p, dict) and now - p.get("at", 0) < OAUTH_STATE_TTL_S}
        pending[state] = {"device": device_id, "verifier": verifier, "redirect": redirect, "at": now}
        _write_pending(cid, env, pending)
    query = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect, "state": state}
    if entry.get("scopes"):
        query["scope"] = " ".join(entry["scopes"])
    if entry.get("pkce"):
        query["code_challenge"] = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query["code_challenge_method"] = "S256"
    return entry["authorize"] + ("&" if "?" in entry["authorize"] else "?") + urllib.parse.urlencode(query)


def _token_request(entry: dict, defn: dict, form: dict, env: Env) -> dict:
    """The token endpoint's answer, from this trusted side; the endpoint must be one the definition lists."""
    url = entry["token"]
    host = urllib.parse.urlsplit(url).hostname or ""
    if not url.startswith("https://") or not definition.host_allowed(host, defn["domains"]):
        raise OAuthError("The sign-in service is not one this connector may use.")
    status, data = env.exchange(url, form)
    if status in (400, 401):
        raise NeedsSignin(f"{defn['title']} no longer accepts the saved sign-in; sign in again.")
    if status != 200 or not isinstance(data.get("access_token"), str) or not data["access_token"]:
        raise OAuthError(f"{defn['title']}'s sign-in service did not give a token; try again.")
    return data


def _seal_tokens(cid: str, data: dict, env: Env, old_refresh: str | None = None) -> None:
    """Seal the new refresh token first: they are single-use, so losing it would lose the sign-in."""
    vault = env.get_vault()
    refresh = data.get("refresh_token") if isinstance(data.get("refresh_token"), str) and data.get("refresh_token") else old_refresh
    if refresh:
        vault.seal(cid, "refresh_token", refresh.encode())
    expires_in = data.get("expires_in")
    expires = env.clock() + (expires_in if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool)
                             and expires_in > 0 else 3600)
    vault.seal(cid, "expires_at", str(int(expires)).encode())
    vault.seal(cid, "access_token", data["access_token"].encode())


def oauth_finish(state: str, code: str, *, device_id: str | None = None, env: Env | None = None) -> str:
    """Exchange the code the provider sent back and seal the tokens; the id of the connector that signed in. The
    state is single-use, expires after ten minutes and, when `device_id` is given, must belong to that device."""
    env = env or default_env()
    if not isinstance(state, str) or not isinstance(code, str) or not code or len(code) > 2000:
        raise OAuthError("The sign-in did not come back complete; start again.")
    try:
        names = sorted(os.listdir(env.paths.root))
    except OSError:
        names = []
    for cid in names:
        if not ID_RE.fullmatch(cid) or not os.path.isfile(_pending_path(cid, env)):
            continue
        with _oauth_lock(env):
            pending = _read_pending(cid, env)
            mine = pending.pop(state, None)
            if mine is None:
                continue
            _write_pending(cid, env, pending)               # single-use, whatever happens next
        if not isinstance(mine, dict) or env.clock() - mine.get("at", 0) >= OAUTH_STATE_TTL_S:
            raise OAuthError("The sign-in took too long; start again.")
        if device_id is not None and mine.get("device") != device_id:
            raise OAuthError("This sign-in was started on another device.")
        defn, entry = _oauth_entry(cid, env)
        client_id, client_secret = _client(entry, env)
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": mine["redirect"],
                "client_id": client_id}
        if client_secret:
            form["client_secret"] = client_secret
        if entry.get("pkce"):
            form["code_verifier"] = mine["verifier"]
        data = _token_request(entry, defn, form, env)
        _seal_tokens(cid, data, env)
        return cid
    raise OAuthError("This sign-in is not one we started, or it has expired; start again.")


def access_token(cid: str, *, env: Env | None = None) -> str:
    """A current access token for the sandbox: the sealed one, or a refreshed one when under five minutes
    are left. The new refresh token is sealed before the access token is returned."""
    env = env or default_env()
    vault = env.get_vault()

    def sealed() -> tuple[str | None, float]:
        value = vault.open(cid, "access_token")
        raw = vault.open(cid, "expires_at")
        try:
            return (value.decode() if value else None), float(raw.decode()) if raw else 0.0
        except ValueError:
            return None, 0.0

    token, expires = sealed()
    if token and expires - env.clock() > REFRESH_BEFORE_S:
        return token
    with _oauth_lock(env):
        token, expires = sealed()                           # another caller may have refreshed meanwhile
        if token and expires - env.clock() > REFRESH_BEFORE_S:
            return token
        defn, entry = _oauth_entry(cid, env)
        refresh = vault.open(cid, "refresh_token")
        if not refresh:
            raise NeedsSignin(f"{defn['title']} needs you to sign in again.")
        client_id, client_secret = _client(entry, env)
        form = {"grant_type": "refresh_token", "refresh_token": refresh.decode(), "client_id": client_id}
        if client_secret:
            form["client_secret"] = client_secret
        data = _token_request(entry, defn, form, env)
        _seal_tokens(cid, data, env, old_refresh=refresh.decode())
        return data["access_token"]


# ── command line ─────────────────────────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["registry"]:
        # registry.json again from the owner's switches as they are now (the feed asks before each run: a memory
        # switch turned on a minute ago must not wait for the next tick to count)
        write_registry(default_env())
        return 0
    if argv[:1] == ["tick"] and len(argv) == 1:
        tick()
        fast()                  # the rest of the minute, for the add-ons that run every 30 seconds; none: returns at once
        return 0
    if argv[:1] == ["fast"] and len(argv) == 1:
        fast()
        return 0
    if len(argv) == 2 and argv[0] == "run":
        try:
            result = run(argv[1], reason="manual")
        except (ValueError, Busy) as e:
            print(f"connectors: {e}", file=sys.stderr)
            return 2
        print(f"connectors: {argv[1]}: {result.state}, {result.episodes} new episode(s)")
        if result.state == "ok" and result.counted:
            print(f"RESULT {result.episodes} item")        # what a run asked for now did (scripts/action_outcome.py)
        return 0 if result.state == "ok" else 1
    print("usage: connectors_run.py tick | fast | run <id> | registry", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
