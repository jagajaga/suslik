# SPDX-License-Identifier: AGPL-3.0-only
"""desk-egress: the static mode of stack/cxegress/proxy.py (the circles design, jagajaga/suslik#94, §4 and §13). Fixed
clients, each with its own bearer and host list; every address check of the run mode. Real sockets on 127.0.0.1, with
the resolver and connector swapped as in tests/test_cxegress.py. Invented hosts only."""
import asyncio
import base64
import importlib.util
import os
import ssl
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROXY_PY = os.path.join(ROOT, "stack/cxegress/proxy.py")
spec = importlib.util.spec_from_file_location("cxegress_static", PROXY_PY)
cx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cx)

STACK_NET = "10.213.7"
PUBLIC = "93.184.216.34"
PSL = cx.psl_list.Suffixes("// test list\ncom\nnet\norg\ntest\n")
GATE_B, LLM_B, FED_B = "g" * 43, "l" * 43, "f" * 43
NAMES = {
    "api.model.example.com": [PUBLIC], "fcm.push.example.net": [PUBLIC], "other.example.org": [PUBLIC],
    "peer.example.org": [PUBLIC],
    "rfc1918.example.org": ["10.1.2.3"], "loop.example.org": ["127.0.0.1"], "link.example.org": ["169.254.169.254"],
    "cgnat.example.org": ["100.64.1.1"], "ula.example.org": ["fd00::1"], "mapped.example.org": ["::ffff:10.0.0.1"],
    "stack.example.org": ["10.213.7.162"], "own.example.org": ["198.51.100.7"],
    "split.example.org": [PUBLIC, "10.0.0.9"],
}
CLIENTS = {"desk-gate": (GATE_B, ["*.push.example.net"]), "desk-llm-proxy": (LLM_B, ["api.model.example.com"]),
           "federation": (FED_B, ["*"])}


def hello(sni):
    ctx = ssl.create_default_context()
    tls = ctx.wrap_bio(ssl.MemoryBIO(), out := ssl.MemoryBIO(), server_hostname=sni)
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    return out.read()


class World:
    def __init__(self):
        self.connects = []
        self.proxy = cx.StaticProxy(CLIENTS, STACK_NET, refuse=["198.51.100.7/32"], resolve=self.resolve,
                                    connect=self.connect, psl=PSL)

    async def resolve(self, host):
        if host not in NAMES:
            raise OSError("no such name")
        return list(NAMES[host])

    async def connect(self, addr, port):
        self.connects.append((addr, port))
        return await asyncio.open_connection("127.0.0.1", self.up_port)

    async def __aenter__(self):
        async def echo(r, w):
            while data := await r.read(65536):
                w.write(b"echo:" + data)
                await w.drain()
            w.close()
        self.up = await asyncio.start_server(echo, "127.0.0.1", 0)
        self.up_port = self.up.sockets[0].getsockname()[1]
        await self.proxy.start("127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc):
        await self.proxy.close(grace=0.1)
        self.up.close()

    async def via(self, host, client="desk-gate", bearer=GATE_B, raw_auth=None):
        r, w = await asyncio.open_connection("127.0.0.1", self.proxy.port)
        head = f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n"
        auth = raw_auth if raw_auth is not None else base64.b64encode(f"{client}:{bearer}".encode()).decode()
        if auth:
            head += f"Proxy-Authorization: Basic {auth}\r\n"
        w.write((head + "\r\n").encode())
        await w.drain()
        status = int((await asyncio.wait_for(r.readline(), 5)).split()[1])
        if status == 200:
            while (await r.readline()) != b"\r\n":
                pass
            h = hello(host)
            w.write(h)
            await w.drain()
            assert await asyncio.wait_for(r.readexactly(5 + len(h)), 5) == b"echo:" + h
        w.close()
        return status


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 30))


def test_each_client_reaches_only_its_own_hosts():
    async def go():
        async with World() as w:
            assert await w.via("fcm.push.example.net") == 200
            assert await w.via("api.model.example.com") == 403                       # not the gate's
            assert await w.via("api.model.example.com", "desk-llm-proxy", LLM_B) == 200
            assert await w.via("fcm.push.example.net", "desk-llm-proxy", LLM_B) == 403
            assert await w.via("other.example.org", "desk-llm-proxy", LLM_B) == 403
            assert await w.via("peer.example.org", "federation", FED_B) == 200       # any public host
            assert w.connects == [(PUBLIC, 443)] * 3
    run(go())


def test_a_bearer_belongs_to_its_client_only():
    async def go():
        async with World() as w:
            assert await w.via("fcm.push.example.net", "desk-gate", LLM_B) == 407
            assert await w.via("api.model.example.com", "desk-gate", LLM_B) == 407
            assert await w.via("fcm.push.example.net", "desk-gate", "x" * 43) == 407
            assert await w.via("fcm.push.example.net", "run", GATE_B) == 407
            assert await w.via("fcm.push.example.net", raw_auth="") == 407
            assert w.connects == []
    run(go())


@pytest.mark.parametrize("host", ["rfc1918.example.org", "loop.example.org", "link.example.org", "cgnat.example.org",
                                  "ula.example.org", "mapped.example.org", "stack.example.org", "own.example.org",
                                  "split.example.org"])
def test_no_client_reaches_a_private_stack_or_own_address_even_with_any_host(host):
    async def go():
        async with World() as w:
            assert await w.via(host, "federation", FED_B) == 403
            assert w.connects == []
    run(go())


def test_ip_literals_and_other_ports_are_refused():
    async def go():
        async with World() as w:
            for target in ("93.184.216.34", "[::1]", "2130706433"):
                assert await w.via(target, "federation", FED_B) == 403
    run(go())


def test_static_clients_from_the_command_line(tmp_path):
    for name, b in (("desk-gate", GATE_B), ("desk-llm-proxy", LLM_B), ("federation", FED_B), ("idle", "i" * 43)):
        (tmp_path / name).write_text(b + "\n")
    got = cx.static_clients([[n, str(tmp_path / n)] for n in ("desk-gate", "desk-llm-proxy", "federation", "idle")],
                            [["desk-gate", "a.push.example.net b.push.example.net"], ["desk-llm-proxy",
                                                                                      "api.model.example.com"],
                             ["federation", "*"], ["desk-gate", ""]])
    assert got == {"desk-gate": (GATE_B, ["a.push.example.net", "b.push.example.net"]),
                   "desk-llm-proxy": (LLM_B, ["api.model.example.com"]), "federation": (FED_B, ["*"])}
    with pytest.raises(ValueError):
        cx.static_clients([["federation", str(tmp_path / "federation")]], [["federation", "*", "a.example.org"]])
    with pytest.raises(ValueError):                         # a wildcard over a public suffix
        cx.StaticProxy({"desk-gate": (GATE_B, ["*.net"])}, STACK_NET, psl=PSL)
    with pytest.raises(ValueError):                         # a short bearer
        cx.StaticProxy({"desk-gate": ("short", ["a.example.net"])}, STACK_NET, psl=PSL)


def test_the_static_mode_has_no_control_socket_and_starts_from_its_flags(tmp_path):
    (tmp_path / "gate").write_text(GATE_B)
    args = cx.parse_args(["--static", "--listen", "127.0.0.1:0", "--stack-net", STACK_NET,
                          "--bearer", "desk-gate", str(tmp_path / "gate"), "--allow", "desk-gate", "a.example.net"])
    assert args.static and args.control is None
    r = subprocess.run([sys.executable, PROXY_PY, "--static"], capture_output=True, text=True)
    assert r.returncode != 0 and "--stack-net" in r.stderr
