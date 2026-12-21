#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""cx-egress: the only way out of the connector sandbox (docs/modules/connectors.md).

`cx-sandbox` is an internal network: a connector run can reach nothing but this proxy, so what this
file refuses is what the sandbox cannot do. It lets through only

  * `CONNECT host:443` (HTTP/1.1, or HTTP/1.0 as Python's http.client sends it): no plain HTTP,
    no other port, no IP literal or odd spelling of one;
  * with `Proxy-Authorization: Basic base64("run:" + token)`, where the token was granted over the
    control socket (a unix socket on a volume the sandbox does not have) for this run, with its
    allowed domains and a lifetime of at most 15 minutes. Nothing on the TCP port can grant. A
    granted domain must be a host name or `*.` over a registrable name: never a wildcard over a
    public suffix (`*.com`, `*.co.uk`), judged by the system's public suffix list; without that
    list no wildcard is accepted (fail closed);
  * to a host in that run's list (exact, or one level under a `*.` wildcard: the engine's own
    `host_allowed`, so the proxy and the definition checks cannot disagree);
  * when every address the proxy itself resolves for the host is public. One private, loopback,
    link-local, CGNAT, multicast, reserved, STACK_NET or `--refuse` answer (the orchestrator lists
    the host's own public addresses there) refuses the whole name (no picking the public one), and
    the proxy dials the first address it resolved, never resolving again, so a name cannot be
    re-pointed into the stack between the check and the connect (DNS rebinding);
  * when the first thing the client sends through the tunnel is a TLS ClientHello whose SNI is the
    CONNECT host: a run cannot open a tunnel to an approved name and then ask the far end for
    another one (domain fronting by SNI; fronting by the HTTP Host inside TLS is out of reach
    without decrypting, see the spec's threat notes).

Every attempt under a valid token is logged for that token (host, outcome, bytes, and a short
fixed reason), which the orchestrator reads into the connector's status. The token itself is
never logged or echoed. Revoking a token, its lifetime running out (checked on every read and
every idle tick, and by a sweep every TICK that sees tunnels which are only waiting to send), or a
re-grant that drops a host, cuts the tunnels it no longer allows: abort, not close, so bytes the
proxy holds for a slow far end are dropped rather than sent after access ended. A tunnel that ends
normally may flush what it holds for LINGER seconds and stays cuttable until its sockets are shut.
SIGTERM stops new connections, lets open tunnels finish for SHUTDOWN_GRACE seconds while revokes
still work, then cuts what is left.

The resolver and the upstream connector are constructor parameters so tests can point a public
address at a server on loopback; nothing from outside the process (command line, environment,
control socket) can change them.

Stdlib only, Python 3.12.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import concurrent.futures
import hmac
import http
import importlib.util
import ipaddress
import json
import os
import re
import signal
import socket
import stat
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))          # appended, not prepended: the repository never shadows the stdlib

from connectors.engine.definition import host_allowed  # noqa: E402


def _load_by_path(name: str, path: Path):
    """Load a module from its file: a `selfadmin` elsewhere on sys.path (there is one among the
    assistant's skills) must not stand in for the repository's."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The public suffix list reader the vault already uses (system package `publicsuffix`).
psl_list = _load_by_path("cxegress_domains", ROOT / "selfadmin" / "domains.py")

PORT = 443
MAX_HEAD = 8 * 1024
HEAD_TIMEOUT = 10.0
CONNECT_TIMEOUT = 10.0
HELLO_TIMEOUT = 10.0
MAX_HELLO = 16 * 1024
MAX_LOOKUPS = 8                 # DNS lookups in flight, counting ones whose waiter gave up
IDLE_TIMEOUT = 120.0
TICK = 5.0                      # how often an open tunnel checks its idle time and its token
MAX_TUNNELS = 32                # per token
MAX_CLIENTS = 256               # in all, authenticated or not
MAX_TTL = 900
MAX_LOG = 1000                  # entries per token; later attempts are still enforced, just not listed
MAX_DOMAINS = 100
CONTROL_LINE = 64 * 1024
HEARTBEAT_EVERY = 30.0
HEARTBEAT_STALE = 90.0
LINGER = 5.0                    # a tunnel that ended may flush what it holds this long, then it is cut
SHUTDOWN_GRACE = 5.0            # on SIGTERM, open tunnels may finish this long (Docker kills at 10 s)
NAME_EVERY = 300.0              # a --refuse-name is looked up again this often once it has answered
NAME_RETRY = 15.0               # and this often until its first answer
# --refuse-name before its first answer: every CONNECT is refused, never an empty refuse set (the healthcheck fails)
REFUSING_ALL = "desk-egress: refusing all: public name not yet resolved"
NAMES_RESOLVED = "desk-egress: public name resolved: refusing its addresses, no longer refusing all"

TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,256}")
LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
STACK_NET_RE = re.compile(r"\d{1,3}\.\d{1,3}\.\d{1,3}")
CGNAT = ipaddress.ip_network("100.64.0.0/10")


# ── addresses and names ──────────────────────────────────────────────────────────────────────────
def stack_network(prefix: str) -> ipaddress.IPv4Network:
    """STACK_NET is the first three octets of the stack's /24 (e.g. `10.213.7`)."""
    if not STACK_NET_RE.fullmatch(prefix or ""):
        raise ValueError("STACK_NET must be three octets, like 10.213.7")
    return ipaddress.IPv4Network(f"{prefix}.0/24")


def private_address(addr: str, stack: ipaddress.IPv4Network, extra=()) -> bool:
    """True unless `addr` is a public unicast address outside the stack and the `extra` networks
    (the host's own public addresses, from `--refuse`). An IPv6 address that
    carries an IPv4 one (mapped, 6to4, Teredo) is judged by that one too (NAT64's 64:ff9b::/96 is
    reserved, so refused whole); anything that does not parse counts as private."""
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return True
    candidates = [ip]
    if ip.version == 6:
        candidates += [ip.ipv4_mapped, ip.sixtofour, ip.teredo[1] if ip.teredo else None]
    for c in filter(None, candidates):
        if (c.is_private or c.is_loopback or c.is_link_local or c.is_multicast or c.is_reserved
                or c.is_unspecified or not c.is_global):
            return True
        if c.version == 4 and (c in CGNAT or c in stack):
            return True
        if any(c.version == n.version and c in n for n in extra):
            return True
    return False


def host_name(raw: str) -> str | None:
    """The CONNECT host as a lowercase name without its one trailing dot, or None when it is not a
    plain DNS name: IP literals in any spelling (1.2.3.4, [::1], 2130706433, 0x7f.1) are refused
    because every top-level domain starts with a letter."""
    host = raw.lower()
    if host.endswith("."):
        host = host[:-1]
    if not host or len(host) > 253:
        return None
    labels = host.split(".")
    if not all(LABEL_RE.fullmatch(label) for label in labels) or not labels[-1][0].isalpha():
        return None
    return host


def load_psl():
    """The system's public suffix list (selfadmin/domains.py reads the same copy), or None: a missing
    file means no wildcards, never a crash. The fixed system path, not selfadmin's MYBOT_PSL override:
    nothing in this service's environment may point the check at another list."""
    try:
        return psl_list.suffixes(psl_list.PSL_PATHS[0])
    except (psl_list.Refused, OSError):
        return None


def grant_domain(raw: str, psl) -> str:
    """A domain as a grant may carry it, lowercased; ValueError with a plain reason otherwise."""
    wild = raw.startswith("*.")
    name = host_name(raw[2:] if wild else raw)
    if name is None:
        raise ValueError("domains must be host names or *. over one")
    if not wild:
        return name
    if psl is None:
        raise ValueError("wildcards need the public suffix list (package publicsuffix)")
    if psl.public_suffix(name) == name:
        raise ValueError("a wildcard must sit over a registrable name, not a public suffix")
    return "*." + name


class Cursor:
    """Reads big-endian fields from a TLS message; ValueError past its end."""

    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise ValueError("truncated")
        self.pos += n
        return self.data[self.pos - n:self.pos]

    def num(self, n: int) -> int:
        return int.from_bytes(self.take(n), "big")

    def vec(self, n: int) -> "Cursor":
        return Cursor(self.take(self.num(n)))

    def done(self) -> bool:
        return self.pos == len(self.data)


def sni_of(hello: bytes) -> str | None:
    """The host_name entry of a ClientHello body's server_name extension (RFC 6066), or None."""
    c = Cursor(hello)
    c.take(2 + 32)                                      # legacy_version, random
    c.vec(1)                                            # session id
    c.vec(2)                                            # cipher suites
    c.vec(1)                                            # compression methods
    if c.done():
        return None
    exts = c.vec(2)
    while not exts.done():
        kind, data = exts.num(2), exts.vec(2)
        if kind == 0:
            names = data.vec(2)
            while not names.done():
                name_type, name = names.num(1), names.vec(2).data
                if name_type == 0:
                    return name.decode("ascii")         # UnicodeDecodeError is a ValueError
    return None


async def read_client_hello(reader) -> tuple[bytes, bytes]:
    """The raw TLS records holding the first handshake message, and that message's body, which
    must be a ClientHello. ValueError if the client sends anything else or more than MAX_HELLO."""
    raw, handshake = b"", b""
    while True:
        header = await reader.readexactly(5)
        size = int.from_bytes(header[3:5], "big")
        if header[0] != 0x16 or header[1] != 3 or not size or len(raw) + 5 + size > MAX_HELLO:
            raise ValueError("not a TLS handshake")
        body = await reader.readexactly(size)
        raw, handshake = raw + header + body, handshake + body
        if len(handshake) >= 4:
            if handshake[0] != 1:
                raise ValueError("not a ClientHello")
            need = 4 + int.from_bytes(handshake[1:4], "big")
            if need > MAX_HELLO:
                raise ValueError("ClientHello too large")
            if len(handshake) >= need:
                return raw, handshake[4:need]


def cut(w) -> None:
    """End a socket now: drop what Python still holds for it (close() would keep sending it, for as
    long as the far end takes) and shut it. Nothing to do once its socket is shut; on 3.11 and 3.12
    abort() raises AttributeError then, after a close() that finished its flush."""
    sock = w.get_extra_info("socket")
    if sock is not None and sock.fileno() == -1:
        return
    w.transport.abort()


async def finish(*writers) -> None:
    """End sockets of a tunnel that is done: close() sends what is buffered, for at most LINGER
    seconds; then, or if this is cancelled, they are cut."""
    for w in writers:
        w.close()
    try:
        await asyncio.wait_for(asyncio.gather(*(w.wait_closed() for w in writers), return_exceptions=True), LINGER)
    except TimeoutError:
        pass
    finally:                                            # also when shutdown cancels the wait
        for w in writers:
            cut(w)


class ResolverBusy(OSError):
    pass


def token_of(values: list[str]) -> str | None:
    """The run token from exactly one `Proxy-Authorization: Basic base64("run:" + token)`."""
    if len(values) != 1:
        return None
    scheme, _, cred = values[0].strip().partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        user, sep, token = base64.b64decode(cred.strip(), validate=True).decode("ascii").partition(":")
    except ValueError:                                  # binascii.Error and UnicodeDecodeError are ValueErrors
        return None
    if user != "run" or not sep or not TOKEN_RE.fullmatch(token):
        return None
    return token


class Refused(Exception):
    def __init__(self, code: int, why: str):
        super().__init__(why)
        self.code, self.why = code, why


# ── grants ───────────────────────────────────────────────────────────────────────────────────────
class Grant:
    def __init__(self, domains: list[str], expires: float):
        self.domains, self.expires = domains, expires
        self.max_tunnels = MAX_TUNNELS
        self.log: list[dict] = []
        self.active = 0
        self.tunnels: dict[asyncio.StreamWriter, tuple[str, asyncio.StreamWriter]] = {}

    def record(self, host: str, ok: bool, why: str) -> dict:
        entry = {"host": host, "ok": ok, "bytes": 0, "why": why}
        if len(self.log) < MAX_LOG:
            self.log.append(entry)
        return entry

    def close_tunnels(self, keep=lambda host: False):
        for client_w, (host, up_w) in list(self.tunnels.items()):
            if not keep(host):
                cut(client_w)
                cut(up_w)


class Proxy:
    def __init__(self, control_sock: str, stack_net: str, *, refuse=(), refuse_names=(), resolve=None, connect=None,
                 clock=time.monotonic, psl=None):
        self.control_sock = control_sock
        self.stack = stack_network(stack_net)
        self.refuse = [ipaddress.ip_network(n, strict=False) for n in refuse]
        # the host's own public names (--refuse-name): each one's last answer, every A and AAAA as /32 and /128
        self.refuse_names = list(dict.fromkeys(refuse_names))
        self._named: dict[str, list] = {}
        self._namer: asyncio.Task | None = None
        self.psl = psl if psl is not None else load_psl()
        self._dns = concurrent.futures.ThreadPoolExecutor(MAX_LOOKUPS, thread_name_prefix="cx-dns")
        self._lookups = 0
        self._lookups_lock = threading.Lock()
        self._resolve = resolve or self.system_resolve
        self._connect = connect or self.system_connect
        self._clock = clock
        self._grants: dict[str, Grant] = {}
        self._clients: set[asyncio.StreamWriter] = set()
        self._controllers: set[asyncio.StreamWriter] = set()
        self._servers: list[asyncio.base_events.Server] = []
        self._tunnels: dict[asyncio.StreamWriter, asyncio.StreamWriter] = {}   # every tunnel: client -> upstream
        self._tasks: set[asyncio.Task] = set()          # client handlers
        self._sweeper: asyncio.Task | None = None
        self._closing = False
        self.port = 0

    # the production resolver and connector: the only ones the command line can build
    async def system_resolve(self, host: str) -> list[str]:
        """getaddrinfo on a pool of its own. A lookup keeps its slot until its thread returns,
        not until its waiter gives up, so a run cannot pile up slow lookups behind the timeout."""
        with self._lookups_lock:
            if self._lookups >= MAX_LOOKUPS:
                raise ResolverBusy("resolver busy")
            self._lookups += 1

        def finished(_):
            with self._lookups_lock:
                self._lookups -= 1
        job = self._dns.submit(socket.getaddrinfo, host, PORT, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        job.add_done_callback(finished)
        infos = await asyncio.wrap_future(job)
        return list(dict.fromkeys(info[4][0] for info in infos))

    async def system_connect(self, addr: str, port: int):
        return await asyncio.open_connection(addr, port)      # a numeric address: no lookup happens here

    # ── the host's own public names ──
    @property
    def refusing_all(self) -> bool:
        """A --refuse-name that has never answered: until it does, nothing is let through."""
        return any(n not in self._named for n in self.refuse_names)

    def refused(self) -> list:
        return self.refuse + [net for nets in self._named.values() for net in nets]

    async def refresh_names(self) -> None:
        """Look each name up (through the resolver only: nothing is dialled). A name that answers replaces its set;
        one that fails or answers nothing keeps its last good set, or, never having answered, keeps all refused."""
        was = self.refusing_all
        for name in self.refuse_names:
            try:
                addrs = await asyncio.wait_for(self._resolve(name), CONNECT_TIMEOUT)
            except (OSError, TimeoutError, UnicodeError):
                addrs = []
            nets = []
            for a in addrs:
                try:
                    nets.append(ipaddress.ip_network(a.split("%", 1)[0]))
                except ValueError:
                    pass
            if nets:
                self._named[name] = nets
        if was and not self.refusing_all:
            print(NAMES_RESOLVED, file=sys.stderr, flush=True)

    async def _start_names(self):
        if not self.refuse_names:
            return
        await self.refresh_names()
        if self.refusing_all:
            print(REFUSING_ALL, file=sys.stderr, flush=True)

        async def again():
            while True:
                await asyncio.sleep(NAME_RETRY if self.refusing_all else NAME_EVERY)
                await self.refresh_names()
        self._namer = asyncio.create_task(again())

    def _stop_names(self):
        if self._namer:
            self._namer.cancel()
            self._namer = None

    # ── lifecycle ──
    async def start(self, host: str, port: int):
        try:
            if stat.S_ISSOCK(os.lstat(self.control_sock).st_mode):
                os.unlink(self.control_sock)                  # left by a previous run of this service
        except FileNotFoundError:
            pass
        old = os.umask(0o177)
        try:
            control = await asyncio.start_unix_server(self._control, self.control_sock, limit=CONTROL_LINE)
        finally:
            os.umask(old)
        self._servers = [control]
        try:
            os.chmod(self.control_sock, 0o600)
            listener = await asyncio.start_server(self._client, host, port, limit=MAX_HEAD)
        except BaseException:
            await self.close()
            raise
        self._servers.append(listener)
        self.port = listener.sockets[0].getsockname()[1]
        self._sweeper = asyncio.create_task(self._sweep())
        await self._start_names()

    async def _sweep(self):
        """Cut the tunnels of expired tokens every TICK: a tunnel whose directions both wait to send
        never reaches its own read-time check."""
        while True:
            await asyncio.sleep(TICK)
            now = self._clock()
            for grant in list(self._grants.values()):
                if grant.expires <= now:
                    grant.close_tunnels()

    async def close(self, grace: float | None = None):
        """Stop taking connections; let open tunnels finish for `grace` (SHUTDOWN_GRACE) seconds, with the
        control socket still answering (a run's revoke still cuts its tunnels); then cut everything
        and remove the control socket. Safe to call twice."""
        self._closing = True
        control, *listener = self._servers or [None]
        for server in listener:
            server.close()
        for w in list(self._clients):                    # connections that have no tunnel get none now
            if w not in self._tunnels:
                cut(w)
        deadline = time.monotonic() + (SHUTDOWN_GRACE if grace is None else grace)
        while self._tunnels and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        self._stop_names()
        if self._sweeper:
            self._sweeper.cancel()
        if control:
            control.close()
        for client_w, up_w in list(self._tunnels.items()):
            cut(client_w)
            cut(up_w)
        for w in list(self._clients) + list(self._controllers):
            cut(w)
        tasks = [t for t in self._tasks if t is not asyncio.current_task()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=1)
        for server in self._servers:
            try:
                await asyncio.wait_for(server.wait_closed(), 1)
            except TimeoutError:
                pass
        self._servers = []
        self._dns.shutdown(wait=False, cancel_futures=True)
        try:
            if stat.S_ISSOCK(os.lstat(self.control_sock).st_mode):
                os.unlink(self.control_sock)
        except FileNotFoundError:
            pass

    # ── the control socket: JSON lines, one reply per request ──
    async def _control(self, reader, writer):
        self._controllers.add(writer)
        try:
            while line := await reader.readline():
                reply = self.command(line)
                await asyncio.sleep(0)                  # the sockets a revoke cut are shut before it is answered
                writer.write(json.dumps(reply).encode() + b"\n")
                await writer.drain()
        except (ValueError, ConnectionError):
            pass
        finally:
            self._controllers.discard(writer)
            writer.close()

    def command(self, line: bytes):
        try:
            msg = json.loads(line)
        except ValueError:
            return {"error": "not json"}
        if not isinstance(msg, dict):
            return {"error": "not an object"}
        token = msg.get("token")
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            return {"error": "token must be 32 or more url-safe characters"}
        op = msg.get("op")
        if op == "grant":
            return self._grant(token, msg.get("domains"), msg.get("ttl"))
        if op == "revoke":
            grant = self._grants.pop(token, None)
            if grant:
                grant.close_tunnels()
            return {"ok": True}
        if op == "log":
            grant = self._grants.get(token)
            if grant is None:
                return {"error": "unknown token"}
            return [dict(e) for e in grant.log]
        return {"error": "unknown op"}

    def _grant(self, token: str, domains, ttl):
        if (not isinstance(domains, list) or not 0 < len(domains) <= MAX_DOMAINS
                or not all(isinstance(d, str) and 0 < len(d) <= 255 for d in domains)):
            return {"error": "domains must be a list of names"}
        try:
            domains = [grant_domain(d, self.psl) for d in domains]
        except ValueError as e:
            return {"error": str(e)}
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl <= 0:
            return {"error": "ttl must be a positive number of seconds"}
        now = self._clock()
        for t, g in list(self._grants.items()):             # forget runs that ended long ago
            if g.expires < now - 3600:
                del self._grants[t]
        expires = now + min(ttl, MAX_TTL)
        grant = self._grants.get(token)
        if grant:
            grant.domains, grant.expires = domains, expires
            grant.close_tunnels(keep=lambda host: host_allowed(host, domains))
        else:
            self._grants[token] = Grant(domains, expires)
        return {"ok": True}

    def _auth(self, values: list[str]) -> str | None:
        """The key of the grant a request's Proxy-Authorization names: here, a run's token."""
        return token_of(values)

    def _allowed(self, host: str, grant: Grant) -> bool:
        return host_allowed(host, grant.domains)

    def _live(self, token: str | None) -> Grant | None:
        grant = self._grants.get(token) if token else None
        return grant if grant and grant.expires > self._clock() else None

    # ── the TCP listener ──
    async def _client(self, reader, writer):
        if len(self._clients) >= MAX_CLIENTS or self._closing:
            if not self._closing:
                print("cx-egress: closed a connection over the client limit", file=sys.stderr, flush=True)
            cut(writer)
            return
        self._clients.add(writer)
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except Refused as r:
            body = r.why.encode() + b"\n"
            extra = b'Proxy-Authenticate: Basic realm="cx-egress"\r\n' if r.code == 407 else b""
            writer.write(b"HTTP/1.1 %d %s\r\n%sContent-Type: text/plain\r\nContent-Length: %d\r\n"
                         b"Connection: close\r\n\r\n%s" % (r.code, http.HTTPStatus(r.code).phrase.encode(), extra, len(body), body))
            print(f"cx-egress: {r.code} {r.why}", file=sys.stderr, flush=True)
            try:
                await writer.drain()
            except ConnectionError:
                pass
        except (ConnectionError, TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            self._clients.discard(writer)
            self._tasks.discard(task)
            writer.close()

    async def _serve(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
        except asyncio.LimitOverrunError:
            raise Refused(400, "request too large") from None
        try:
            lines = head[:-4].decode("ascii").split("\r\n")
        except UnicodeDecodeError:
            raise Refused(400, "bad request") from None
        parts = lines[0].split(" ")
        if len(parts) != 3 or parts[2] not in ("HTTP/1.1", "HTTP/1.0") or not parts[0].isalpha():
            raise Refused(400, "bad request")
        method, target, _ = parts
        auth = []
        for line in lines[1:]:
            name, colon, value = line.partition(":")
            if not colon:
                raise Refused(400, "bad request")
            if name.strip().lower() == "proxy-authorization":
                auth.append(value)
        token = self._auth(auth)
        grant = self._live(token)
        raw_host, _, port = target.rpartition(":")
        host = host_name(raw_host) if method == "CONNECT" else None

        def refuse(code: int, why: str):
            if grant:
                grant.record(host or "", False, why)
            raise Refused(code, why)

        if method != "CONNECT":
            refuse(405, "method not allowed")
        if grant is None:
            raise Refused(407, "no token" if not auth else "token not accepted")
        if port != str(PORT):
            refuse(403, "port not allowed")
        if host is None:
            refuse(403, "not a host name")
        if not self._allowed(host, grant):
            refuse(403, "not approved")
        if self._closing:
            refuse(503, "shutting down")
        if grant.active >= grant.max_tunnels:
            refuse(403, "too many connections")
        grant.active += 1
        try:
            await self._tunnel(grant, token, host, reader, writer, refuse)
        finally:
            grant.active -= 1

    async def _tunnel(self, grant, token, host, reader, writer, refuse):
        if self.refusing_all:
            refuse(503, "public name not yet resolved")
        try:
            addrs = await asyncio.wait_for(self._resolve(host), CONNECT_TIMEOUT)
        except ResolverBusy:
            refuse(502, "resolver busy")
        except (OSError, TimeoutError, UnicodeError):
            addrs = []
        if not addrs:
            refuse(502, "name not found")
        if any(private_address(a, self.stack, self.refused()) for a in addrs):
            refuse(403, "private address")
        try:
            up_r, up_w = await asyncio.wait_for(self._connect(addrs[0], PORT), CONNECT_TIMEOUT)
        except (OSError, TimeoutError):
            refuse(502, "connect failed")
        if self._live(token) is not grant or not self._allowed(host, grant):
            cut(up_w)                                         # revoked, expired or narrowed while we dialled
            raise Refused(407, "token not accepted")
        grant.tunnels[writer] = (host, up_w)
        self._tunnels[writer] = up_w
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            why = ""
            try:
                raw, hello = await asyncio.wait_for(read_client_hello(reader), HELLO_TIMEOUT)
                sni = sni_of(hello)
                if sni is None:
                    why = "no sni"
                elif host_name(sni) != host:
                    why = "sni mismatch"
            except (ValueError, asyncio.IncompleteReadError):
                why = "not tls"
            except TimeoutError:
                why = "no tls hello"
            if why:
                grant.record(host, False, why)
                print(f"cx-egress: closed a tunnel to {host}: {why}", file=sys.stderr, flush=True)
                return
            entry = grant.record(host, True, "approved")
            print(f"cx-egress: tunnel to {host}", file=sys.stderr, flush=True)
            if self._live(token) is not grant:
                return
            entry["bytes"] += len(raw)
            up_w.write(raw)
            await up_w.drain()
            await self._pipe(grant, token, entry, reader, writer, up_r, up_w)
        finally:
            # still listed while it flushes, so a revoke, expiry or shutdown can cut it meanwhile
            try:
                if self._live(token) is grant and self._allowed(host, grant):
                    await finish(writer, up_w)
            finally:
                cut(writer)
                cut(up_w)
                grant.tunnels.pop(writer, None)
                self._tunnels.pop(writer, None)

    async def _pipe(self, grant, token, entry, client_r, client_w, up_r, up_w):
        """Copy both ways until both sides end, the tunnel is idle for IDLE_TIMEOUT (both
        directions quiet), or the token is revoked or expires: checked after every read, so a busy
        tunnel cannot outlive its token, and on every idle tick, so a quiet one cannot either."""
        last = [time.monotonic()]

        def end():
            cut(client_w)
            cut(up_w)

        async def one(src, dst):
            while True:
                try:
                    data = await asyncio.wait_for(src.read(65536), TICK)
                except TimeoutError:
                    if time.monotonic() - last[0] >= IDLE_TIMEOUT or self._live(token) is not grant:
                        return end()
                    continue
                except ConnectionError:
                    return
                if self._live(token) is not grant:
                    return end()
                if not data:
                    if dst.can_write_eof() and not dst.is_closing():
                        try:
                            dst.write_eof()
                        except OSError:
                            pass
                    return
                if dst.is_closing():
                    return
                last[0] = time.monotonic()
                entry["bytes"] += len(data)
                dst.write(data)
                try:
                    await dst.drain()
                except ConnectionError:
                    return

        await asyncio.gather(one(client_r, up_w), one(up_r, client_w))


# ── desk-egress: the static mode ─────────────────────────────────────────────────────────────────
CLIENT_RE = re.compile(r"[a-z][a-z0-9-]{0,40}")
ANY_PUBLIC_HOST = "*"


class StaticProxy(Proxy):
    """desk-egress (the circles design, §4 and §13): the same CONNECT proxy with fixed clients instead of per-run grants.
    Each client has its own bearer (a file stack-init.py makes) and its own host list, set at start and never changed
    from outside: desk-llm-proxy the model provider's API host, desk-gate the Web Push hosts the owner's setting names,
    federation (phase 4) `*`, any public host. A client authenticates with
    `Proxy-Authorization: Basic base64("<client>:" + bearer)`. Every address check of the run mode holds: after DNS,
    pinned, and never a private, loopback, link-local, CGNAT, unique-local, IPv4-mapped, stack or refused address.
    There is no control socket."""

    def __init__(self, clients: dict[str, tuple[str, list[str]]], stack_net: str, max_tunnels=None, **kw):
        super().__init__("", stack_net, **kw)
        self._bearers: dict[str, str] = {}
        for name, (bearer, hosts) in clients.items():
            if not CLIENT_RE.fullmatch(name) or name == "run" or not TOKEN_RE.fullmatch(bearer or ""):
                raise ValueError(f"client {name!r}: a name of lowercase letters (not `run`, the run mode's) and a "
                                 "bearer of 32 or more url-safe characters")
            if bearer in self._bearers.values():
                raise ValueError(f"client {name!r}: two clients share a bearer")
            domains = [ANY_PUBLIC_HOST] if hosts == [ANY_PUBLIC_HOST] else [grant_domain(h, self.psl) for h in hosts]
            self._bearers[name] = bearer
            self._grants[name] = Grant(domains, float("inf"))
        for name, n in (max_tunnels or {}).items():
            if name not in self._grants or isinstance(n, bool) or not isinstance(n, int) or not 0 < n <= MAX_CLIENTS:
                raise ValueError(f"--max-tunnels {name}: a client of this proxy and a number from 1 to {MAX_CLIENTS}")
            self._grants[name].max_tunnels = n

    def command(self, line: bytes):
        """No control socket here, and nothing may grant, widen, cut or read a static client: every request is
        answered as for a token this proxy does not know."""
        return {"error": "unknown token"}

    def _auth(self, values: list[str]) -> str | None:
        if len(values) != 1:
            return None
        scheme, _, cred = values[0].strip().partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            user, sep, bearer = base64.b64decode(cred.strip(), validate=True).decode("ascii").partition(":")
        except ValueError:
            return None
        want = self._bearers.get(user)
        if not sep or want is None or not hmac.compare_digest(bearer.encode(), want.encode()):
            return None
        return user

    def _allowed(self, host: str, grant: Grant) -> bool:
        return grant.domains == [ANY_PUBLIC_HOST] or host_allowed(host, grant.domains)

    async def start(self, host: str, port: int):
        await self._start_names()                     # refusing all from the first CONNECT until a name answers
        listener = await asyncio.start_server(self._client, host, port, limit=MAX_HEAD)
        self._servers = [None, listener]
        self.port = listener.sockets[0].getsockname()[1]

    async def close(self, grace: float | None = None):
        self._closing = True
        self._stop_names()
        for server in self._servers[1:]:
            server.close()
        deadline = time.monotonic() + (SHUTDOWN_GRACE if grace is None else grace)
        while self._tunnels and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        for client_w, up_w in list(self._tunnels.items()):
            cut(client_w)
            cut(up_w)
        for w in list(self._clients):
            cut(w)
        tasks = [t for t in self._tasks if t is not asyncio.current_task()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=1)
        self._servers = []
        self._dns.shutdown(wait=False, cancel_futures=True)


def static_clients(bearers: list[list[str]], allows: list[list[str]]) -> dict[str, tuple[str, list[str]]]:
    """--bearer NAME FILE and --allow NAME HOST... into {name: (bearer, hosts)}. A client with no host reaches
    nothing and is left out; `*` must stand alone."""
    out: dict[str, tuple[str, list[str]]] = {}
    hosts: dict[str, list[str]] = {}
    for name, *rest in allows:
        hosts.setdefault(name, []).extend(h for item in rest for h in item.split() if h)
    for name, path in bearers:
        with open(path, encoding="ascii") as f:
            bearer = f.read().strip()
        hs = hosts.get(name, [])
        if ANY_PUBLIC_HOST in hs and hs != [ANY_PUBLIC_HOST]:
            raise ValueError(f"client {name}: `*` stands alone")
        if hs:
            out[name] = (bearer, hs)
    return out


# ── the command line ─────────────────────────────────────────────────────────────────────────────
def parse_args(argv):
    ap = argparse.ArgumentParser(prog="cx-egress", description="The connector sandbox's egress proxy.")
    ap.add_argument("--listen", default="0.0.0.0:3128",
                    help="host[,host...]:port to listen on (default 0.0.0.0:3128)")
    ap.add_argument("--control", help="path of the control unix socket (created mode 0600)")
    ap.add_argument("--stack-net", help="the stack's /24 as three octets, e.g. 10.213.7")
    ap.add_argument("--refuse", action="append", default=[], metavar="CIDR",
                    help="an extra network never to connect to (repeatable): the host's own public addresses")
    ap.add_argument("--refuse-name", action="append", default=[], metavar="NAME",
                    help="the host's own public name (repeatable): its A and AAAA addresses, looked up at start and "
                         "every few minutes, are refused; until it first answers, every CONNECT is")
    ap.add_argument("--heartbeat", help="file written every 30 s while the proxy runs (with `refusing all` while it is)")
    ap.add_argument("--static", action="store_true",
                    help="desk-egress: fixed clients (--bearer, --allow) instead of a control socket")
    ap.add_argument("--bearer", nargs=2, action="append", default=[], metavar=("CLIENT", "FILE"),
                    help="static mode: a client's bearer file (repeatable)")
    ap.add_argument("--allow", nargs="+", action="append", default=[], metavar="CLIENT HOST",
                    help="static mode: the hosts a client may reach (repeatable; `*` is any public host)")
    ap.add_argument("--max-tunnels", nargs=2, action="append", default=[], metavar=("CLIENT", "N"),
                    help=f"static mode: a client's cap on open tunnels (default {MAX_TUNNELS})")
    ap.add_argument("--check", metavar="HEARTBEAT", help="exit 0 if this heartbeat file is fresh, else 1")
    args = ap.parse_args(argv)
    if args.check is None and args.static and not args.stack_net:
        ap.error("--stack-net is required")
    if args.check is None and not args.static and not (args.control and args.stack_net):
        ap.error("--control and --stack-net are required")
    for cidr in args.refuse:
        try:
            ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            ap.error(f"--refuse {cidr!r} is not an address or network")
    for name in args.refuse_name:
        if host_name(name) != name.lower():
            ap.error(f"--refuse-name {name!r} is not a host name")
    return args


def beat(path: str, proxy: "Proxy") -> None:
    """The heartbeat: fresh every HEARTBEAT_EVERY, and saying `refusing all` while a --refuse-name has never answered,
    which --check reads as unhealthy."""
    Path(path).write_text("refusing all\n" if proxy.refusing_all else "")


def check(path: str) -> int:
    """0 while the heartbeat is fresh and the proxy is not refusing everything for an unresolved public name."""
    try:
        fresh = time.time() - os.stat(path).st_mtime < HEARTBEAT_STALE
        return 0 if fresh and not Path(path).read_text().startswith("refusing all") else 1
    except OSError:
        return 1


def listen_address(value: str) -> tuple[str | list[str], int]:
    """--listen HOST[,HOST...]:PORT: one port on each of the hosts (desk-egress listens on its two stack addresses,
    never on all of them). ValueError on an empty host or a port that is not a number."""
    host, _, port = value.rpartition(":")
    hosts = host.split(",")
    if not port.isdigit() or not all(hosts):
        raise ValueError(f"--listen HOST[,HOST...]:PORT (got {value!r})")
    return (hosts if len(hosts) > 1 else hosts[0]), int(port)


async def serve(args) -> None:
    host, port = listen_address(args.listen)
    if args.static:
        caps = {}
        for name, n in args.max_tunnels:
            if not n.isdigit():
                raise SystemExit(f"--max-tunnels {name}: N is a number")
            caps[name] = int(n)
        proxy = StaticProxy(static_clients(args.bearer, args.allow), args.stack_net, refuse=args.refuse,
                            refuse_names=args.refuse_name, max_tunnels=caps)
        where = f"clients {', '.join(sorted(proxy._bearers)) or 'none'}"
    else:
        proxy = Proxy(args.control, args.stack_net, refuse=args.refuse, refuse_names=args.refuse_name)
        where = f"control {args.control}"
    await proxy.start(host, port)
    print(f"cx-egress: listening on {host}:{proxy.port}, {where}, {len(proxy.refuse)} extra "
          f"refused network(s), public suffix list {'loaded' if proxy.psl else 'MISSING: wildcards refused'}",
          file=sys.stderr, flush=True)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        while not stop.is_set():
            if args.heartbeat:
                beat(args.heartbeat, proxy)
            try:
                await asyncio.wait_for(stop.wait(), HEARTBEAT_EVERY)
            except TimeoutError:
                pass
    finally:
        await proxy.close()


def main(argv=None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.check is not None:
        return check(args.check)
    asyncio.run(serve(args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
