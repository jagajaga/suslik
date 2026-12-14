# SPDX-License-Identifier: AGPL-3.0-only
"""desk-egress: the static mode of stack/cxegress/proxy.py (the circles design, jagajaga/suslik#94, §4 and §13). Fixed
clients, each with its own bearer and host list; every address check of the run mode. Real sockets on 127.0.0.1, with
the resolver and connector swapped as in tests/test_cxegress.py. Invented hosts only."""
import asyncio
import base64
import json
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
    "peer.example.org": [PUBLIC], "a.fcm.push.example.net": [PUBLIC], "push.example.net": [PUBLIC],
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


def test_a_wildcard_push_host_is_exactly_one_label_deep():
    """`*.push.example.net` reaches fcm.push.example.net only: not the apex, not two labels down (the same rule as
    desk-gate's, so a notice the gate allows is one desk-egress lets out)."""
    async def go():
        async with World() as w:
            assert await w.via("fcm.push.example.net") == 200
            assert await w.via("a.fcm.push.example.net") == 403
            assert await w.via("push.example.net") == 403
            assert w.connects == [(PUBLIC, 443)]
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
                                  "ula.example.org", "mapped.example.org", "stack.example.org", "split.example.org"])
def test_no_client_reaches_a_private_or_stack_address_even_with_any_host(host):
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


def test_it_listens_on_each_named_address_and_nowhere_else():
    assert cx.listen_address("10.213.7.236,10.213.7.253:3128") == (["10.213.7.236", "10.213.7.253"], 3128)
    assert cx.listen_address("127.0.0.1:0") == ("127.0.0.1", 0)
    for bad in ("10.213.7.236,:3128", ":3128", "10.213.7.236:port", "10.213.7.236"):
        with pytest.raises(ValueError):
            cx.listen_address(bad)

    async def go():
        p = cx.StaticProxy(CLIENTS, STACK_NET, psl=PSL)
        port = free_port()
        await p.start(["127.0.0.1", "127.0.0.2"], port)
        try:
            for host in ("127.0.0.1", "127.0.0.2"):
                _, w = await asyncio.open_connection(host, port)
                w.close()
            with pytest.raises(OSError):
                await asyncio.open_connection("127.0.0.3", port)
        finally:
            await p.close(grace=0.1)
    run(go())


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_static_mode_has_no_control_socket_and_starts_from_its_flags(tmp_path):
    (tmp_path / "gate").write_text(GATE_B)
    args = cx.parse_args(["--static", "--listen", "127.0.0.1:0", "--stack-net", STACK_NET,
                          "--bearer", "desk-gate", str(tmp_path / "gate"), "--allow", "desk-gate", "a.example.net"])
    assert args.static and args.control is None
    r = subprocess.run([sys.executable, PROXY_PY, "--static"], capture_output=True, text=True)
    assert r.returncode != 0 and "--stack-net" in r.stderr


def test_nothing_on_a_control_socket_can_grant_widen_cut_or_read_a_static_client():
    p = cx.StaticProxy(CLIENTS, STACK_NET, psl=PSL)
    for msg in ({"op": "grant", "token": GATE_B, "domains": ["evil.example.org"], "ttl": 600},
                {"op": "revoke", "token": GATE_B}, {"op": "log", "token": GATE_B},
                {"op": "grant", "token": "x" * 43, "domains": ["evil.example.org"], "ttl": 600}):
        assert p.command(json.dumps(msg).encode()) == {"error": "unknown token"}
    assert p._grants["desk-gate"].domains == ["*.push.example.net"] and set(p._grants) == set(CLIENTS)
    assert p.control_sock == ""


def test_no_client_is_named_run_and_no_two_share_a_bearer():
    with pytest.raises(ValueError):
        cx.StaticProxy({"run": (GATE_B, ["a.example.net"])}, STACK_NET, psl=PSL)
    with pytest.raises(ValueError):
        cx.StaticProxy({"desk-gate": (GATE_B, ["a.example.net"]), "federation": (GATE_B, ["*"])}, STACK_NET, psl=PSL)


def test_each_client_has_its_own_tunnel_cap():
    p = cx.StaticProxy(CLIENTS, STACK_NET, psl=PSL, max_tunnels={"federation": 200})
    assert p._grants["federation"].max_tunnels == 200 and p._grants["desk-gate"].max_tunnels == cx.MAX_TUNNELS
    for bad in ({"nobody": 3}, {"federation": 0}, {"federation": 10 ** 6}):
        with pytest.raises(ValueError):
            cx.StaticProxy(CLIENTS, STACK_NET, psl=PSL, max_tunnels=bad)

    async def go():
        w = World()
        w.proxy = cx.StaticProxy(CLIENTS, STACK_NET, resolve=w.resolve, connect=w.connect, psl=PSL,
                                 max_tunnels={"desk-gate": 1})
        async with w:
            r, wr = await asyncio.open_connection("127.0.0.1", w.proxy.port)       # one open tunnel, held
            auth = base64.b64encode(f"desk-gate:{GATE_B}".encode()).decode()
            wr.write(f"CONNECT fcm.push.example.net:443 HTTP/1.1\r\nProxy-Authorization: Basic {auth}\r\n\r\n".encode())
            await wr.drain()
            assert b" 200 " in await asyncio.wait_for(r.readline(), 5)
            assert await w.via("fcm.push.example.net") == 403                       # the second is over the cap
            assert await w.via("peer.example.org", "federation", FED_B) == 200       # another client's own cap
            wr.close()
    run(go())


def test_the_stand_in_resolver_is_reachable_from_tests_only():
    """A test may hand the proxy a resolver and a connector (federation's two-stack test reaches a peer on a private
    CI network that way); nothing outside the process can: no flag, no environment variable."""
    r = subprocess.run([sys.executable, PROXY_PY, "--help"], capture_output=True, text=True)
    assert r.returncode == 0
    import re
    assert set(re.findall(r"(--[a-z-]+)", r.stdout)) == {
        "--help", "--listen", "--control", "--stack-net", "--refuse", "--refuse-name", "--heartbeat", "--check",
        "--static", "--bearer", "--allow", "--max-tunnels"}
    src = open(PROXY_PY, encoding="utf-8").read()
    assert "os.environ" not in src and "getenv" not in src


# ── this server's own public names (--refuse-name; the circles spec: desk-egress refuses the server's public IP) ──
# Documentation addresses only. The proxy already refuses them as reserved, so these tests judge an address by the
# refused set alone (`own_only`): what is left is exactly the --refuse-name rule.
OWN_V4, OWN_V4_NEW, OWN_V6 = "203.0.113.9", "203.0.113.10", "2001:db8::9"


class Names:
    """A resolver whose answers a test changes: None is a failed lookup."""
    def __init__(self, **answers):
        self.answers = {"own.example.net": [OWN_V4], "peer-a.example.org": [OWN_V4],
                        "peer-b.example.org": [OWN_V4_NEW], "peer-6.example.org": [OWN_V6], **answers}
        self.asked = []

    async def __call__(self, host):
        self.asked.append(host)
        a = self.answers.get(host)
        if a is None:
            raise OSError("no answer")
        return list(a)


@pytest.fixture
def own_only(monkeypatch):
    monkeypatch.setattr(cx, "private_address", lambda a, stack, extra=(): any(
        cx.ipaddress.ip_address(a).version == n.version and cx.ipaddress.ip_address(a) in n for n in extra))


def named_world(names, refuse_names=("own.example.net",)):
    w = World()
    w.proxy = cx.StaticProxy(CLIENTS, STACK_NET, refuse_names=refuse_names, resolve=names, connect=w.connect, psl=PSL)
    return w


def test_a_host_on_the_server_s_own_address_is_refused_and_follows_the_name(own_only):
    names = Names()

    async def go():
        async with named_world(names) as w:
            assert await w.via("peer-a.example.org", "federation", FED_B) == 403    # the server's own address
            assert await w.via("peer-b.example.org", "federation", FED_B) == 200
            names.answers["own.example.net"] = [OWN_V4_NEW]                      # the name moves
            await w.proxy.refresh_names()
            assert await w.via("peer-a.example.org", "federation", FED_B) == 200    # the old address goes through
            assert await w.via("peer-b.example.org", "federation", FED_B) == 403    # the new one is refused
            names.answers["own.example.net"] = None                              # a failed lookup keeps the set
            await w.proxy.refresh_names()
            assert await w.via("peer-b.example.org", "federation", FED_B) == 403
            assert await w.via("peer-a.example.org", "federation", FED_B) == 200
            assert w.connects == [(OWN_V4_NEW, 443), (OWN_V4, 443), (OWN_V4, 443)]
    run(go())


def test_until_the_name_first_answers_every_connect_is_refused_undialled(own_only, capsys):
    names = Names(**{"own.example.net": None})

    async def go():
        async with named_world(names) as w:
            assert w.proxy.refusing_all
            for host, client, bearer in (("peer-b.example.org", "federation", FED_B),
                                         ("fcm.push.example.net", "desk-gate", GATE_B)):
                assert await w.via(host, client, bearer) == 503
            assert w.connects == [] and set(names.asked) == {"own.example.net"}  # nothing else looked up or dialled
            assert capsys.readouterr().err.count(cx.REFUSING_ALL) == 1
            names.answers["own.example.net"] = [OWN_V4]
            await w.proxy.refresh_names()
            assert not w.proxy.refusing_all and cx.NAMES_RESOLVED in capsys.readouterr().err
            assert await w.via("peer-b.example.org", "federation", FED_B) == 200
            assert await w.via("peer-a.example.org", "federation", FED_B) == 403
    run(go())


@pytest.mark.parametrize("answer, refused, through", [
    ([OWN_V6], ["2001:db8::9/128"], "peer-a.example.org"),                     # AAAA only
    ([OWN_V4, OWN_V6], ["203.0.113.9/32", "2001:db8::9/128"], None),           # both
])
def test_a_names_a_and_aaaa_answers_are_each_refused(own_only, answer, refused, through):
    names = Names(**{"own.example.net": answer})

    async def go():
        async with named_world(names) as w:
            assert [str(n) for n in w.proxy.refused()] == refused
            assert await w.via("peer-6.example.org", "federation", FED_B) == 403
            if through:
                assert await w.via(through, "federation", FED_B) == 200
            else:
                assert await w.via("peer-a.example.org", "federation", FED_B) == 403
    run(go())


def test_the_heartbeat_says_refusing_all_and_the_healthcheck_fails_on_it(tmp_path):
    beat = tmp_path / "heartbeat"
    p = cx.StaticProxy(CLIENTS, STACK_NET, refuse_names=["own.example.net"], psl=PSL)
    cx.beat(str(beat), p)
    assert p.refusing_all and cx.check(str(beat)) == 1
    p._named["own.example.net"] = [cx.ipaddress.ip_network(OWN_V4)]
    cx.beat(str(beat), p)
    assert cx.check(str(beat)) == 0
    cx.beat(str(beat), cx.StaticProxy(CLIENTS, STACK_NET, psl=PSL))         # no --refuse-name: never refusing all
    assert cx.check(str(beat)) == 0
    with pytest.raises(SystemExit):
        cx.parse_args(["--static", "--stack-net", STACK_NET, "--refuse-name", "203.0.113.9"])


def _desk_egress_argv(env):
    """desk-egress's compose command, run by a real sh with the proxy swapped for printf: the argv it would get."""
    import re
    import yaml
    cmd = yaml.safe_load(open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8"))["services"]["desk-egress"]["command"]
    script = re.sub(r"\$\{[A-Z_]+:-([^}]*)\}", r"\1", cmd[2]).replace("$$", "$")
    script = script.replace("exec python3 stack/cxegress/proxy.py", "printf '%s\\n'")
    r = subprocess.run(["sh", "-c", script], env={"PATH": os.environ["PATH"], **env}, capture_output=True, text=True,
                       check=True)
    return r.stdout.splitlines()


def test_compose_passes_each_of_this_server_s_public_names():
    argv = _desk_egress_argv({"SUSLIK_PUBLIC_NAME": "suslik.example.org", "SUSLIK_FALLBACK_NAME": "fallback.example.net",
                              "FEDERATION_PUBLIC_NAME": "fed.example.org", "CX_EGRESS_REFUSE": "198.51.100.7/32"})
    pairs = [argv[i + 1] for i, a in enumerate(argv) if a == "--refuse-name"]
    assert pairs == ["suslik.example.org", "fallback.example.net", "fed.example.org"]
    assert argv[argv.index("--refuse") + 1] == "198.51.100.7/32"                # an explicit list still counts
    assert "--refuse-name" not in _desk_egress_argv({"SUSLIK_PUBLIC_NAME": "", "SUSLIK_FALLBACK_NAME": ""})
    import yaml
    env = yaml.safe_load(open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8"))["services"]["desk-egress"][
        "environment"]
    assert {k: env[k] for k in ("SUSLIK_PUBLIC_NAME", "SUSLIK_FALLBACK_NAME", "FEDERATION_PUBLIC_NAME")} == {
        k: f"${{{k}:-}}" for k in ("SUSLIK_PUBLIC_NAME", "SUSLIK_FALLBACK_NAME", "FEDERATION_PUBLIC_NAME")}


@pytest.mark.parametrize("mode", [["--static"], ["--control", "/nonexistent/control.sock"]])
def test_the_command_line_hands_each_name_to_the_proxy(monkeypatch, mode):
    seen = {}

    class Stop(Exception):
        pass

    def made(*a, **kw):
        seen.update(kw)
        raise Stop
    monkeypatch.setattr(cx, "StaticProxy" if mode == ["--static"] else "Proxy", made)
    args = cx.parse_args([*mode, "--listen", "127.0.0.1:0", "--stack-net", STACK_NET,
                          "--refuse-name", "own.example.net", "--refuse-name", "fallback.example.net"])
    with pytest.raises(Stop):
        asyncio.run(cx.serve(args))
    assert seen["refuse_names"] == ["own.example.net", "fallback.example.net"]


def test_no_client_reaches_an_address_on_the_refuse_list_even_with_any_host(own_only):
    """--refuse (CX_EGRESS_REFUSE): judged by the refused set alone, as its documentation address is reserved anyway;
    another documentation address goes through, so the refusal is the list's."""
    async def go():
        w = World()
        w.proxy = cx.StaticProxy(CLIENTS, STACK_NET, refuse=["198.51.100.7/32"], resolve=Names(**NAMES), connect=w.connect,
                                 psl=PSL)
        async with w:
            assert await w.via("own.example.org", "federation", FED_B) == 403
            assert await w.via("peer-a.example.org", "federation", FED_B) == 200
            assert w.connects == [(OWN_V4, 443)]
    run(go())
