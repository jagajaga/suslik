# SPDX-License-Identifier: AGPL-3.0-only
"""The connector sandbox's egress proxy (stack/cxegress/proxy.py, spec §6): the only way out of
`cx-sandbox`, so every refusal here is a hole in the sandbox if it fails.

Real sockets on 127.0.0.1. The tests swap the proxy's resolver (which name gives which address)
and its upstream connector (where an address actually leads: the fake upstream on loopback), so a
run can reach a test server while the address checks see the same addresses production would."""
import asyncio
import base64
import importlib.util
import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROXY_PY = os.path.join(ROOT, "stack/cxegress/proxy.py")
spec = importlib.util.spec_from_file_location("cxegress", PROXY_PY)
cx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cx)

TOKEN = "t0k3n-" + "a" * 40
OTHER = "other-" + "b" * 40
PUBLIC = "93.184.216.34"
STACK_NET = "10.213.7"
# A small public suffix list in the system file's format, so the tests do not depend on the host's copy.
PSL = cx.psl_list.Suffixes("// test list\ncom\nnet\norg\nuk\nco.uk\n*.ck\n!www.ck\n")


def client_hello(sni):
    """A real ClientHello, as Python's ssl module writes it, asking for `sni` (None: no SNI)."""
    ctx = ssl.create_default_context()
    if sni is None:
        ctx.check_hostname = False
    tls = ctx.wrap_bio(ssl.MemoryBIO(), out := ssl.MemoryBIO(), server_hostname=sni)
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    return out.read()


HELLO = client_hello("api.example.com")


class World:
    """A proxy, its control socket, a fake upstream that echoes, and a record of connects."""

    def __init__(self, names=None, clock=None, upstream="echo", **options):
        self.mode = upstream                              # "echo", or "stall": never reads, sends without end
        self.up_writers = []                              # the proxy's own sockets to the upstream
        self.dir = tempfile.mkdtemp(prefix="cx")          # short: unix socket paths are limited
        self.control = os.path.join(self.dir, "control.sock")
        self.names = {"api.example.com": [PUBLIC], "a.example.net": [PUBLIC], "a.b.example.net": [PUBLIC],
                      "other.example.org": [PUBLIC]}
        self.names.update(names or {})
        self.connects = []
        self.resolves = []
        options.setdefault("psl", PSL)
        if clock:
            options["clock"] = clock
        self.proxy = cx.Proxy(self.control, STACK_NET, resolve=self.resolve, connect=self.connect, **options)

    async def resolve(self, host):
        self.resolves.append(host)
        if host not in self.names:
            raise OSError("no such name")
        return list(self.names[host])

    async def connect(self, addr, port):
        self.connects.append((addr, port))
        r, w = await asyncio.open_connection("127.0.0.1", self.upstream_port)
        self.up_writers.append(w)
        return r, w

    async def __aenter__(self):
        async def echo(r, w):
            try:
                while data := await r.read(65536):
                    w.write(b"echo:" + data)
                    await w.drain()
            finally:
                w.close()

        async def stall(r, w):                            # a far end that never reads and never stops sending
            try:
                while True:
                    w.write(b"s" * 65536)
                    await w.drain()
            except ConnectionError:
                pass
            finally:
                w.close()
        self.upstream = await asyncio.start_server(echo if self.mode == "echo" else stall, "127.0.0.1", 0)
        self.upstream_port = self.upstream.sockets[0].getsockname()[1]
        await self.proxy.start("127.0.0.1", 0)
        self.port = self.proxy.port
        return self

    async def __aexit__(self, *exc):
        await self.proxy.close(grace=0.1)             # tests that leave tunnels open do not wait out the grace
        self.upstream.close()
        await self.upstream.wait_closed()
        shutil.rmtree(self.dir, ignore_errors=True)

    async def ctl(self, msg):
        r, w = await asyncio.open_unix_connection(self.control)
        w.write((msg if isinstance(msg, bytes) else json.dumps(msg).encode()) + b"\n")
        await w.drain()
        line = await r.readline()
        w.close()
        return json.loads(line)

    async def grant(self, domains, token=TOKEN, ttl=600):
        assert await self.ctl({"op": "grant", "token": token, "domains": domains, "ttl": ttl}) == {"ok": True}

    async def log(self, token=TOKEN):
        return await self.ctl({"op": "log", "token": token})

    async def request(self, head: bytes):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(head)
        await w.drain()
        return r, w

    async def connect_via(self, target, token=TOKEN, method="CONNECT", version="HTTP/1.1"):
        head = f"{method} {target} {version}\r\nHost: {target}\r\n"
        if token is not None:
            head += f"Proxy-Authorization: Basic {base64.b64encode(f'run:{token}'.encode()).decode()}\r\n"
        r, w = await self.request((head + "\r\n").encode())
        status = await asyncio.wait_for(r.readline(), 5)
        return int(status.split()[1]), r, w

    async def open(self, host="api.example.com", token=TOKEN, sni=None):
        """A tunnel through which the ClientHello for `sni` (default: `host`) went and came back."""
        code, r, w = await self.connect_via(f"{host}:443", token=token)
        assert code == 200
        while (await r.readline()) != b"\r\n":
            pass
        hello = client_hello(sni or host)
        w.write(hello)
        await w.drain()
        assert await asyncio.wait_for(r.readexactly(5 + len(hello)), 5) == b"echo:" + hello
        return r, w


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


async def body(r):
    data = await asyncio.wait_for(r.read(), 5)
    return data.split(b"\r\n\r\n", 1)[1].decode()


# ── the allowed path ─────────────────────────────────────────────────────────────────────────────
def test_an_approved_host_gets_a_tunnel_to_the_address_the_proxy_resolved():
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            code, r, w = await world.connect_via("API.Example.com.:443")
            assert code == 200
            while (await r.readline()) != b"\r\n":
                pass
            w.write(HELLO + b"hello")
            await w.drain()
            # the echo server answers each chunk it reads, so the bytes may come back in one piece or two
            echoed = b""
            while len(echoed.replace(b"echo:", b"")) < len(HELLO) + 5:
                echoed += await asyncio.wait_for(r.read(65536), 5)
            assert echoed.replace(b"echo:", b"") == HELLO + b"hello"
            w.close()
            await asyncio.sleep(0.1)
            # the name was resolved once, by the proxy, and the address it got is the one dialled
            assert world.resolves == ["api.example.com"]
            assert world.connects == [(PUBLIC, 443)]
            log = await world.log()
            assert log == [{"host": "api.example.com", "ok": True, "bytes": len(HELLO) + 5 + len(echoed), "why": "approved"}]
    run(go())


def test_bytes_the_client_sends_with_the_request_head_are_not_lost():
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            auth = base64.b64encode(f"run:{TOKEN}".encode()).decode()
            r, w = await world.request(
                f"CONNECT api.example.com:443 HTTP/1.0\r\nProxy-Authorization: Basic {auth}\r\n\r\n".encode() + HELLO)
            assert (await r.readline()).split()[1] == b"200"
            while (await r.readline()) != b"\r\n":
                pass
            assert await asyncio.wait_for(r.readexactly(5 + len(HELLO)), 5) == b"echo:" + HELLO
            w.close()
    run(go())


def test_wildcards_match_exactly_one_level():
    async def go():
        async with World() as world:
            await world.grant(["*.example.net"])
            _, w = await world.open("a.example.net")
            w.close()
            for host in ("a.b.example.net", "example.net"):
                code, r, w = await world.connect_via(f"{host}:443")
                assert code == 403
                assert await body(r) == "not approved\n"
            await asyncio.sleep(0.1)
            assert [e["why"] for e in await world.log()] == ["approved", "not approved", "not approved"]
    run(go())


# ── refusals ─────────────────────────────────────────────────────────────────────────────────────
def test_a_host_not_in_the_list_is_refused_and_logged():
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            code, r, _ = await world.connect_via("other.example.org:443")
            assert code == 403
            assert await body(r) == "not approved\n"
            assert world.resolves == [] and world.connects == []
            assert await world.log() == [{"host": "other.example.org", "ok": False, "bytes": 0, "why": "not approved"}]
    run(go())


def test_plain_http_is_refused():
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            code, r, _ = await world.connect_via("http://api.example.com/", method="GET")
            assert code == 405
            assert await body(r) == "method not allowed\n"
            assert world.connects == []
            assert (await world.log())[0]["why"] == "method not allowed"
    run(go())


@pytest.mark.parametrize("port", ["80", "8443", "443x", "0443", ""])
def test_ports_other_than_443_are_refused(port):
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            code, r, _ = await world.connect_via(f"api.example.com:{port}")
            assert code == 403
            assert await body(r) == "port not allowed\n"
            assert world.connects == []
    run(go())


@pytest.mark.parametrize("target", ["93.184.216.34:443", "[::1]:443", "[2606:2800::1]:443", "2130706433:443",
                                   "0x7f.1:443", "a..b:443", "-a.com:443", "a_b.com:443", "x" * 300 + ".com:443"])
def test_addresses_and_malformed_names_are_refused(target):
    async def go():
        async with World() as world:
            await world.grant(["*.example.com", "api.example.com"])
            code, r, _ = await world.connect_via(target)
            assert code == 403
            assert await body(r) == "not a host name\n"
            assert world.resolves == [] and world.connects == []
    run(go())


@pytest.mark.parametrize("token", [None, "unknown-" + "c" * 40, "", "run"])
def test_missing_or_unknown_tokens_get_407(token):
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            code, r, _ = await world.connect_via("api.example.com:443", token=token)
            assert code == 407
            text = (await asyncio.wait_for(r.read(), 5)).decode()
            assert "Proxy-Authenticate: Basic" in text
            assert world.connects == []
    run(go())


def test_a_bad_authorization_header_gets_407():
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            good = "Basic " + base64.b64encode(f"run:{TOKEN}".encode()).decode()
            r, _ = await world.request(f"CONNECT api.example.com:443 HTTP/1.1\r\nProxy-Authorization: {good}\r\n"
                                       f"proxy-authorization: {good}\r\n\r\n".encode())
            assert (await r.readline()).split()[1] == b"407"             # two answers are no answer
            for auth in ["Bearer " + TOKEN, "Basic !!!notbase64", "Basic " + base64.b64encode(f"other:{TOKEN}".encode()).decode()]:
                r, _ = await world.request(f"CONNECT api.example.com:443 HTTP/1.1\r\nProxy-Authorization: {auth}\r\n\r\n".encode())
                assert (await r.readline()).split()[1] == b"407"
            assert world.connects == []
    run(go())


def test_a_revoked_token_gets_407():
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            assert await world.ctl({"op": "revoke", "token": TOKEN}) == {"ok": True}
            code, _, _ = await world.connect_via("api.example.com:443")
            assert code == 407
    run(go())


def test_an_expired_token_gets_407_and_the_ttl_is_capped():
    now = [1000.0]

    async def go():
        async with World(clock=lambda: now[0]) as world:
            await world.grant(["api.example.com"], ttl=60)
            await world.grant(["api.example.com"], token=OTHER, ttl=100000)
            code, _, w = await world.connect_via("api.example.com:443")
            assert code == 200
            w.close()
            now[0] += 61
            code, _, _ = await world.connect_via("api.example.com:443")
            assert code == 407
            code, _, w = await world.connect_via("api.example.com:443", token=OTHER)
            assert code == 200
            w.close()
            now[0] += 900
            code, _, _ = await world.connect_via("api.example.com:443", token=OTHER)
            assert code == 407
    run(go())


def test_revoking_closes_open_tunnels():
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            code, r, _ = await world.connect_via("api.example.com:443")
            assert code == 200
            assert await world.ctl({"op": "revoke", "token": TOKEN}) == {"ok": True}
            await asyncio.wait_for(r.read(), 5)            # EOF: the tunnel is gone
    run(go())


def test_a_token_revoked_while_the_proxy_dials_gets_no_tunnel():
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            dial = world.connect

            async def revoke_then_dial(addr, port):
                assert await world.ctl({"op": "revoke", "token": TOKEN}) == {"ok": True}
                return await dial(addr, port)
            world.proxy._connect = revoke_then_dial
            code, _, _ = await world.connect_via("api.example.com:443")
            assert code == 407
    run(go())


def test_an_expiring_token_closes_its_open_tunnels(monkeypatch):
    monkeypatch.setattr(cx, "TICK", 0.05)
    now = [1000.0]

    async def go():
        async with World(clock=lambda: now[0]) as world:
            await world.grant(["api.example.com"], ttl=60)
            r, _ = await world.open()
            now[0] += 61
            assert await asyncio.wait_for(r.read(), 5) == b""
    run(go())


def test_a_busy_tunnel_does_not_outlive_its_token(monkeypatch):
    """Steady traffic never lets a read time out: the token is checked after every read too."""
    monkeypatch.setattr(cx, "TICK", 0.05)
    now = [1000.0]

    async def go():
        async with World(clock=lambda: now[0]) as world:
            await world.grant(["api.example.com"], ttl=60)
            r, w = await world.open()
            now[0] += 61
            for _ in range(60):                              # 1.2 s of a byte every 20 ms: 24 ticks
                try:
                    w.write(b"x")
                    await w.drain()
                except ConnectionError:
                    return
                if not await asyncio.wait_for(r.read(100), 2):
                    return
                await asyncio.sleep(0.02)
            pytest.fail("the tunnel stayed open after its token expired")
    run(go())


def test_a_regrant_closes_tunnels_to_hosts_it_drops():
    async def go():
        async with World() as world:
            await world.grant(["api.example.com", "a.example.net"])
            kept_r, kept_w = await world.open("api.example.com")
            dropped_r, _ = await world.open("a.example.net")
            await world.grant(["api.example.com"])
            assert await asyncio.wait_for(dropped_r.read(), 5) == b""
            kept_w.write(b"still")
            await kept_w.drain()
            assert await asyncio.wait_for(kept_r.readexactly(10), 5) == b"echo:still"
    run(go())


# ── access ending mid-connection, and shutdown ──────────────────────────────────────────────────
def gone(w):
    """The proxy's socket behind this writer is really closed: not just closing, which a socket still
    sending what it has buffered also is."""
    return w.get_extra_info("socket").fileno() == -1


async def eventually(pred, within):
    end = time.monotonic() + within
    while not pred():
        if time.monotonic() > end:
            return False
        await asyncio.sleep(0.01)
    return True


async def open_stalled(world):
    """A tunnel to a far end that never reads and never stops sending, from a client that does the
    same: the proxy ends up holding bytes for both sides that it cannot send, so both of its copying
    directions wait to send and none waits to read."""
    code, r, w = await world.connect_via("api.example.com:443")
    assert code == 200
    while (await r.readline()) != b"\r\n":
        pass
    w.write(HELLO)
    while True:
        w.write(b"c" * 65536)
        try:
            await asyncio.wait_for(w.drain(), 0.5)
        except TimeoutError:
            break
    return r, w


def test_revoking_cuts_a_tunnel_at_once_even_with_bytes_it_cannot_send():
    """A plain close() would go on sending what the proxy holds, for as long as the far end takes."""
    async def go():
        async with World(upstream="stall") as world:
            await world.grant(["api.example.com"])
            _, w = await open_stalled(world)
            sockets = world.up_writers + list(world.proxy._clients)
            assert len(sockets) == 2 and not any(map(gone, sockets))
            assert await world.ctl({"op": "revoke", "token": TOKEN}) == {"ok": True}
            assert all(map(gone, sockets))                  # by the time the revoke is answered
            w.transport.abort()
    run(go())


def test_an_expiring_token_cuts_a_tunnel_that_waits_to_send_both_ways(monkeypatch):
    """Neither direction is reading, so no read times out to notice the expiry: the proxy's own
    sweep must, within a tick."""
    monkeypatch.setattr(cx, "TICK", 0.05)
    now = [1000.0]

    async def go():
        async with World(clock=lambda: now[0], upstream="stall") as world:
            await world.grant(["api.example.com"], ttl=60)
            _, w = await open_stalled(world)
            sockets = world.up_writers + list(world.proxy._clients)
            await asyncio.sleep(0.2)
            assert not any(map(gone, sockets))
            now[0] += 61
            assert await eventually(lambda: all(map(gone, sockets)), 1)
            w.transport.abort()
    run(go())


def test_a_tunnel_that_cannot_finish_sending_is_cut_after_a_short_linger(monkeypatch):
    monkeypatch.setattr(cx, "LINGER", 0.2)

    async def go():
        server_side = []

        async def never_read(r, w):
            server_side.append(w)
        server = await asyncio.start_server(never_read, "127.0.0.1", 0)
        _, w = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        while True:                                          # more than the kernel will take
            w.write(b"x" * 65536)
            try:
                await asyncio.wait_for(w.drain(), 0.3)
            except TimeoutError:
                break
        start = time.monotonic()
        await cx.finish(w)
        assert await eventually(lambda: gone(w), 0.5) and time.monotonic() - start < 1
        for s in server_side:
            s.transport.abort()
        server.close()
    run(go())


def test_shutdown_cuts_every_tunnel_after_the_grace_and_removes_the_control_socket(monkeypatch):
    monkeypatch.setattr(cx, "SHUTDOWN_GRACE", 0.3)

    async def go():
        async with World(upstream="stall") as world:
            await world.grant(["api.example.com"])
            _, w = await open_stalled(world)
            sockets = world.up_writers + list(world.proxy._clients)
            start = time.monotonic()
            await asyncio.wait_for(world.proxy.close(), 3)
            assert time.monotonic() - start < 2
            assert all(map(gone, sockets))
            assert not os.path.exists(world.control)
            with pytest.raises(OSError):
                await world.connect_via("api.example.com:443")
            w.transport.abort()
    run(go())


def test_shutdown_lets_open_tunnels_finish_and_still_answers_revokes(monkeypatch):
    monkeypatch.setattr(cx, "SHUTDOWN_GRACE", 10)

    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            await world.grant(["api.example.com"], token=OTHER)
            r, w = await world.open()
            other_r, _ = await world.open(token=OTHER)
            closing = asyncio.create_task(world.proxy.close())
            await asyncio.sleep(0.1)
            with pytest.raises(OSError):                     # no new connections
                await world.connect_via("api.example.com:443")
            w.write(b"more")                                 # the open one still works
            await w.drain()
            assert await asyncio.wait_for(r.readexactly(9), 5) == b"echo:more"
            assert await world.ctl({"op": "revoke", "token": OTHER}) == {"ok": True}
            assert await asyncio.wait_for(other_r.read(), 5) == b""
            start = time.monotonic()
            w.close()                                        # the last tunnel ends: shutdown does not wait out the grace
            await asyncio.wait_for(closing, 5)
            assert time.monotonic() - start < 2
            assert not os.path.exists(world.control)
    run(go())


@pytest.mark.parametrize("addr", ["10.1.2.3", "127.0.0.1", "169.254.169.254", "100.64.0.1", "100.127.255.254",
                                  "10.213.7.5", "192.168.1.1", "172.16.0.1", "0.0.0.0", "224.0.0.1", "240.0.0.1",
                                  "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:10.213.7.5", "::",
                                  "ff02::1", "64:ff9b::a00:1", "2002:a00:1::1", "fe80::1%eth0"])
def test_a_host_resolving_to_a_private_address_is_refused(addr):
    async def go():
        async with World(names={"api.example.com": [addr]}) as world:
            await world.grant(["api.example.com"])
            code, r, _ = await world.connect_via("api.example.com:443")
            assert code == 403
            assert await body(r) == "private address\n"
            assert world.connects == []
            assert (await world.log())[0] == {"host": "api.example.com", "ok": False, "bytes": 0, "why": "private address"}
    run(go())


def test_one_private_address_among_public_ones_refuses_the_whole_name():
    async def go():
        async with World(names={"api.example.com": [PUBLIC, "10.213.7.2"]}) as world:
            await world.grant(["api.example.com"])
            code, _, _ = await world.connect_via("api.example.com:443")
            assert code == 403
            assert world.connects == []
    run(go())


def test_the_stack_net_is_private_even_when_it_is_not_rfc1918():
    assert cx.private_address("10.213.7.9", cx.stack_network("10.213.7"))
    assert cx.private_address("203.0.113.9", cx.stack_network("203.0.113"))
    assert cx.private_address("8.8.4.9", cx.stack_network("8.8.4"))
    assert not cx.private_address("8.8.8.8", cx.stack_network("8.8.4"))
    for public in ("8.8.8.8", "::ffff:8.8.8.8", "2606:2800:220:1:248:1893:25c8:1946"):
        assert not cx.private_address(public, cx.stack_network(STACK_NET))
    for bad in ("10.213", "10.213.7.0/24", "10.213.300", "a.b.c", ""):
        with pytest.raises(ValueError):
            cx.stack_network(bad)


def test_a_name_that_does_not_resolve_is_reported_not_dialled():
    async def go():
        async with World() as world:
            await world.grant(["nowhere.example.com"])
            code, _, _ = await world.connect_via("nowhere.example.com:443")
            assert code == 502
            assert world.connects == []
            assert (await world.log())[0]["why"] == "name not found"
    run(go())


def test_the_production_resolver_refuses_loopback():
    """No injected resolver: the real getaddrinfo answers `localhost` with a loopback address."""
    async def go():
        d = tempfile.mkdtemp(prefix="cx")
        proxy = cx.Proxy(os.path.join(d, "c.sock"), STACK_NET)
        await proxy.start("127.0.0.1", 0)
        try:
            r, w = await asyncio.open_unix_connection(os.path.join(d, "c.sock"))
            w.write(json.dumps({"op": "grant", "token": TOKEN, "domains": ["localhost"], "ttl": 60}).encode() + b"\n")
            assert json.loads(await r.readline()) == {"ok": True}
            auth = base64.b64encode(f"run:{TOKEN}".encode()).decode()
            cr, cw = await asyncio.open_connection("127.0.0.1", proxy.port)
            cw.write(f"CONNECT localhost:443 HTTP/1.1\r\nProxy-Authorization: Basic {auth}\r\n\r\n".encode())
            assert (await cr.readline()).split()[1] == b"403"
            assert await body(cr) == "private address\n"
        finally:
            await proxy.close()
            shutil.rmtree(d, ignore_errors=True)
    run(go())


def test_the_resolver_and_connector_cannot_be_chosen_from_outside_the_process():
    """Only the constructor can swap them: the command line and the environment cannot."""
    with pytest.raises(SystemExit):
        cx.parse_args(["--control", "/x", "--stack-net", STACK_NET, "--resolve", "x"])
    src = open(PROXY_PY).read()
    assert "os.environ" not in src and "getenv" not in src
    p = cx.Proxy("/x", STACK_NET)
    assert p._resolve.__func__ is cx.Proxy.system_resolve and p._connect.__func__ is cx.Proxy.system_connect


# ── the TLS ClientHello ──────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("first, why", [
    (client_hello("other.example.org"), "sni mismatch"),
    (client_hello(None), "no sni"),
    (b"GET / HTTP/1.1\r\nHost: api.example.com\r\n\r\n", "not tls"),
    (b"\x17\x03\x03\x00\x05hello", "not tls"),                        # application data first
    (b"\x16\x03\x01\x00\x05\x02\x00\x00\x01\x00", "not tls"),       # a handshake, but no ClientHello
    (b"\x16\x03\x01\x40\x01" + b"\x00" * 16385, "not tls"),             # a record over 16 KB
    (b"\x17" + HELLO[1:], "not tls"),                                 # a ClientHello in the wrong record type
    (HELLO[:5] + b"\x02" + HELLO[6:], "not tls"),                     # a whole handshake that is not a ClientHello
    (b"\x16\x03\x01\x00\x04\x01\x00\x3e\x80"                          # claims 16000 bytes, then sends them
     + b"\x16\x03\x01\x00\x01\x00" * 3000, "not tls"),                # in 1-byte records: over 16 KB on the wire
    (HELLO[:5] + HELLO[5:60], "no tls hello"),                       # stalls mid-record
])
def test_the_first_bytes_must_be_a_client_hello_for_the_connect_host(monkeypatch, first, why):
    monkeypatch.setattr(cx, "HELLO_TIMEOUT", 0.3)

    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            code, r, w = await world.connect_via("api.example.com:443")
            assert code == 200
            while (await r.readline()) != b"\r\n":
                pass
            w.write(first)
            await w.drain()
            assert await asyncio.wait_for(r.read(), 5) == b""                # closed, nothing echoed
            assert await world.log() == [{"host": "api.example.com", "ok": False, "bytes": 0, "why": why}]
    run(go())


def test_a_client_hello_split_over_records_is_read_whole():
    hello = client_hello("api.example.com")
    body = hello[5:]
    split = b"".join(b"\x16\x03\x01" + len(part).to_bytes(2, "big") + part for part in (body[:50], body[50:]))

    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            code, r, w = await world.connect_via("api.example.com:443")
            assert code == 200
            while (await r.readline()) != b"\r\n":
                pass
            w.write(split)
            await w.drain()
            assert await asyncio.wait_for(r.readexactly(5 + len(split)), 5) == b"echo:" + split
    run(go())


def test_the_sni_compares_like_the_connect_host():
    raw = client_hello("api.example.com")
    assert cx.sni_of(raw[9:]) == "api.example.com"
    for bad in (b"", raw[9:40], b"\x03\x03" + b"\x00" * 32 + b"\xff"):
        with pytest.raises(ValueError):
            cx.sni_of(bad)


# ── the host's own addresses, and the resolver's bounds ─────────────────────────────────────────
def test_extra_refused_networks_cover_the_hosts_own_public_addresses():
    async def go():
        async with World(names={"api.example.com": ["8.8.8.8"], "other.example.org": ["2606:4700::1111"]},
                         refuse=["8.8.8.8/32", "2606:4700::/32"]) as world:
            await world.grant(["api.example.com", "other.example.org"])
            for host in ("api.example.com", "other.example.org"):
                code, r, _ = await world.connect_via(f"{host}:443")
                assert code == 403
                assert await body(r) == "private address\n"
            assert world.connects == []
    run(go())
    assert cx.private_address("::ffff:8.8.8.8", cx.stack_network(STACK_NET), [cx.ipaddress.ip_network("8.8.8.8/32")])
    assert cx.parse_args(["--control", "/x", "--stack-net", STACK_NET, "--refuse", "8.8.8.8", "--refuse",
                          "2606:4700::/32"]).refuse == ["8.8.8.8", "2606:4700::/32"]
    with pytest.raises(SystemExit):
        cx.parse_args(["--control", "/x", "--stack-net", STACK_NET, "--refuse", "not-a-network"])


def test_slow_lookups_keep_their_slot_until_their_thread_returns(monkeypatch):
    """A run cannot queue unbounded lookups behind the resolve timeout: an abandoned lookup still
    holds one of MAX_LOOKUPS slots, and further lookups are refused until it really ends."""
    import threading
    release = threading.Event()
    calls = []

    def slow_getaddrinfo(host, *a, **kw):
        calls.append(host)
        release.wait(10)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
    monkeypatch.setattr(cx.socket, "getaddrinfo", slow_getaddrinfo)

    async def go():
        proxy = cx.Proxy("/nonexistent", STACK_NET, psl=PSL)
        try:
            for i in range(cx.MAX_LOOKUPS):
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(proxy.system_resolve(f"h{i}.example.com"), 0.05)
            with pytest.raises(cx.ResolverBusy):
                await proxy.system_resolve("one-more.example.com")
            release.set()
            for _ in range(100):
                if proxy._lookups == 0:
                    break
                await asyncio.sleep(0.02)
            assert await proxy.system_resolve("after.example.com") == ["8.8.8.8"]
            assert len(calls) == cx.MAX_LOOKUPS + 1
        finally:
            release.set()
            proxy._dns.shutdown(wait=True)
    run(go())


def test_a_busy_resolver_is_reported():
    async def go():
        async with World() as world:
            async def busy(host):
                raise cx.ResolverBusy("resolver busy")
            world.proxy._resolve = busy
            await world.grant(["api.example.com"])
            code, _, _ = await world.connect_via("api.example.com:443")
            assert code == 502
            assert (await world.log())[0]["why"] == "resolver busy"
    run(go())


def test_closing_a_connection_over_the_client_limit_is_logged(monkeypatch, capsys):
    monkeypatch.setattr(cx, "MAX_CLIENTS", 1)

    async def go():
        async with World() as world:
            _, first = await world.request(b"CONNECT api.exa")
            await asyncio.sleep(0.1)
            r, _ = await world.request(b"CONNECT api.example.com:443 HTTP/1.1\r\n\r\n")
            try:
                assert await asyncio.wait_for(r.read(), 5) == b""
            except ConnectionResetError:                     # closed with our request unread
                pass
            first.close()
    run(go())
    assert "over the client limit" in capsys.readouterr().err


# ── limits ───────────────────────────────────────────────────────────────────────────────────────
def test_an_oversized_request_head_is_refused():
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            r, w = await world.request(b"CONNECT api.example.com:443 HTTP/1.1\r\nX: " + b"a" * 9000 + b"\r\n\r\n")
            assert (await asyncio.wait_for(r.readline(), 5)).split()[1] == b"400"
            assert world.connects == []
    run(go())


def test_a_slow_request_head_times_out(monkeypatch):
    monkeypatch.setattr(cx, "HEAD_TIMEOUT", 0.2)

    async def go():
        async with World() as world:
            r, w = await world.request(b"CONNECT api.exa")
            assert await asyncio.wait_for(r.read(), 5) == b""
    run(go())


def test_an_idle_tunnel_is_closed(monkeypatch):
    monkeypatch.setattr(cx, "IDLE_TIMEOUT", 0.3)
    monkeypatch.setattr(cx, "TICK", 0.05)

    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            r, w = await world.open()
            for _ in range(4):                               # activity keeps it open past the idle time
                w.write(b"x")
                await w.drain()
                assert await asyncio.wait_for(r.readexactly(6), 5) == b"echo:x"
                await asyncio.sleep(0.15)
            start = time.monotonic()
            assert await asyncio.wait_for(r.read(), 5) == b""
            assert time.monotonic() - start < 2
    run(go())


def test_a_token_has_at_most_32_open_tunnels():
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            open_ = []
            for _ in range(cx.MAX_TUNNELS):
                code, _, w = await world.connect_via("api.example.com:443")
                assert code == 200
                open_.append(w)
            code, r, _ = await world.connect_via("api.example.com:443")
            assert code == 403
            assert await body(r) == "too many connections\n"
            open_.pop().close()
            await asyncio.sleep(0.2)
            code, _, w = await world.connect_via("api.example.com:443")
            assert code == 200
    run(go())


def test_the_log_per_token_is_bounded(monkeypatch):
    monkeypatch.setattr(cx, "MAX_LOG", 2)

    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            for _ in range(4):
                code, _, _ = await world.connect_via("other.example.org:443")
                assert code == 403                                     # still refused once the log is full
            assert len(await world.log()) == 2
    run(go())


# ── the control socket ───────────────────────────────────────────────────────────────────────────
def test_the_control_socket_is_private_and_validates_what_it_is_told():
    async def go():
        async with World() as world:
            assert stat.S_IMODE(os.stat(world.control).st_mode) == 0o600
            bad = [{"op": "grant", "token": "short", "domains": ["a.com"], "ttl": 60},
                   {"op": "grant", "token": "x" * 31 + "!", "domains": ["a.com"], "ttl": 60},
                   {"op": "grant", "token": TOKEN, "domains": "a.com", "ttl": 60},
                   {"op": "grant", "token": TOKEN, "domains": [1], "ttl": 60},
                   {"op": "grant", "token": TOKEN, "domains": ["a.com"], "ttl": 0},
                   {"op": "grant", "token": TOKEN, "domains": ["a.com"], "ttl": True},
                   {"op": "grant", "token": TOKEN, "domains": ["a.com"]},
                   {"op": "log", "token": "unknown-" + "c" * 40},
                   {"op": "explode"}, ["grant"], "not json"]
            for msg in bad:
                reply = await world.ctl(msg if not isinstance(msg, str) else msg.encode())
                assert set(reply) == {"error"}, msg
                assert TOKEN not in json.dumps(reply)
            await world.grant(["a.com"])
            assert await world.log() == []
    run(go())


def test_nothing_on_the_proxy_port_can_grant():
    async def go():
        async with World() as world:
            grant = json.dumps({"op": "grant", "token": TOKEN, "domains": ["api.example.com"], "ttl": 600})
            r, w = await world.request(grant.encode() + b"\r\n\r\n")
            assert (await r.readline()).split()[1] in (b"400", b"405")
            code, _, _ = await world.connect_via("api.example.com:443")
            assert code == 407
    run(go())


def test_the_log_never_holds_the_token(capsys):
    async def go():
        async with World() as world:
            await world.grant(["api.example.com"])
            await world.connect_via("api.example.com:80")
            await world.connect_via("other.example.org:443")
            await world.connect_via("api.example.com:443", token="unknown-" + "c" * 40)
            assert TOKEN not in json.dumps(await world.log())
    run(go())
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err and "unknown-" not in out.out + out.err


@pytest.mark.parametrize("domains, ok", [
    (["*.example.com"], True), (["*.example.co.uk"], True), (["api.example.com."], True), (["www.ck"], True),
    (["*.com"], False), (["*"], False), (["*.co.uk"], False), (["*.uk"], False), (["*.foo.ck"], False),
    (["*.*.example.com"], False), (["api.*.example.com"], False), (["1.2.3.4"], False), (["a_b.example.com"], False),
    (["api.example.com", "*.org"], False),
])
def test_granted_domains_must_be_names_and_wildcards_must_not_cover_a_public_suffix(domains, ok):
    async def go():
        async with World() as world:
            reply = await world.ctl({"op": "grant", "token": TOKEN, "domains": domains, "ttl": 60})
            assert (reply == {"ok": True}) is ok, reply
    run(go())


def test_without_the_public_suffix_list_no_wildcard_is_granted(monkeypatch):
    monkeypatch.setattr(cx.psl_list, "PSL_PATHS", ("/nonexistent/public_suffix_list.dat",))
    monkeypatch.setattr(cx.psl_list, "_cache", {})
    monkeypatch.delenv("MYBOT_PSL", raising=False)
    assert cx.load_psl() is None

    async def go():
        async with World(psl=None) as world:
            assert world.proxy.psl is None
            reply = await world.ctl({"op": "grant", "token": TOKEN, "domains": ["*.example.com"], "ttl": 60})
            assert "public suffix list" in reply["error"]
            await world.grant(["api.example.com"])
    run(go())


def test_a_granted_domain_is_matched_in_its_normal_form():
    async def go():
        async with World() as world:
            await world.grant(["API.Example.com."])
            _, w = await world.open("api.example.com")
            w.close()
    run(go())


# ── the command line ─────────────────────────────────────────────────────────────────────────────
def test_the_script_starts_from_the_project_root_and_heartbeats():
    d = tempfile.mkdtemp(prefix="cx")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    hb = os.path.join(d, "hb")
    proc = subprocess.Popen([sys.executable, "-I", "stack/cxegress/proxy.py", "--listen", f"127.0.0.1:{port}",
                             "--control", os.path.join(d, "c.sock"), "--stack-net", STACK_NET, "--heartbeat", hb],
                            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 10
        while not os.path.exists(hb) and time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.05)
        assert os.path.exists(hb), proc.stdout.read() if proc.poll() is not None else "no heartbeat"
        check = [sys.executable, "-I", "stack/cxegress/proxy.py", "--check", hb]
        assert subprocess.run(check, cwd=ROOT).returncode == 0
        old = time.time() - 600
        os.utime(hb, (old, old))
        assert subprocess.run(check, cwd=ROOT).returncode == 1
        assert subprocess.run([sys.executable, "-I", "stack/cxegress/proxy.py", "--check", hb + ".missing"],
                              cwd=ROOT).returncode == 1
        # SIGTERM with a connection open: it stops in time (well inside Docker's 10 s) and cleans up
        with socket.create_connection(("127.0.0.1", port)) as c:
            c.sendall(b"CONNECT api.exa")
            time.sleep(0.1)
            proc.terminate()
            assert proc.wait(3) == 0                       # a client without a tunnel is not waited for
        assert not os.path.exists(os.path.join(d, "c.sock"))
    finally:
        proc.terminate()
        proc.wait(10)
        shutil.rmtree(d, ignore_errors=True)
