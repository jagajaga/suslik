# SPDX-License-Identifier: AGPL-3.0-only
"""The circles end-to-end run's one seam: tests/e2e/circles_egress.py, desk-egress with a stand-in model provider.

It must stay a test's: only the e2e run's compose override mounts it; compose.yml and every overlay run desk-egress
from stack/cxegress/proxy.py and never name it; no image's build context takes it in. And it admits exactly one host
name, one IPv4 address and port 443, and says at start that it is a test."""
import asyncio
import glob
import importlib.util
import ipaddress
import os
import re
import sys

import pytest

yaml = pytest.importorskip("yaml")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENTRY = os.path.join("tests", "e2e", "circles_egress.py")


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


eg = _load("circles_egress_t", ENTRY)
cx = _load("cxegress_for_e2e", os.path.join("stack", "cxegress", "proxy.py"))


def _compose_files():
    return ["stack/compose.yml"] + sorted(os.path.relpath(p, ROOT).replace(os.sep, "/")
                                          for p in glob.glob(os.path.join(ROOT, "stack", "optional", "*", "*.yml")))


# ── it stays a test's ──
def test_no_compose_file_names_the_e2e_egress_and_desk_egress_runs_the_real_proxy():
    for rel in _compose_files():
        text = open(os.path.join(ROOT, rel), encoding="utf-8").read()
        assert "circles_egress" not in text and "tests/e2e" not in text, rel
    svc = yaml.load(open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8"), Loader=yaml.BaseLoader)
    cmd = svc["services"]["desk-egress"]["command"]
    assert cmd[:2] == ["sh", "-c"]
    assert re.findall(r"\bexec (\S+ \S+)", cmd[2]) == ["python3 stack/cxegress/proxy.py"]
    assert "--static" in cmd[2] and "/e2e/" not in cmd[2]


def test_no_image_takes_the_e2e_egress_in():
    """Every build context (compose, its overlays, the release's image list) lies outside tests/e2e/, so no image can
    carry the file, whatever its Dockerfile copies."""
    contexts = set()
    for rel in _compose_files():
        doc = yaml.load(open(os.path.join(ROOT, rel), encoding="utf-8"), Loader=yaml.BaseLoader) or {}
        for svc in (doc.get("services") or {}).values():
            b = svc.get("build") if isinstance(svc, dict) else None
            if b:
                contexts.add(re.sub(r"\$\{[A-Z_]+:-([^}]*)\}", r"\1", b if isinstance(b, str) else b["context"]))
    pins = _load("pins_for_e2e", os.path.join("scripts", "pins.py"))
    contexts |= {i["context"] for i in pins.build_matrix()}
    assert len(contexts) >= 10, contexts
    entry = os.path.realpath(os.path.join(ROOT, ENTRY))
    for c in sorted(contexts):
        ctx = os.path.realpath(os.path.join(ROOT, c))
        assert os.path.commonpath([ctx, entry]) != ctx, f"build context {c} holds {ENTRY}"
    for df in glob.glob(os.path.join(ROOT, "**", "Dockerfile*"), recursive=True):
        if "node_modules" not in df:
            assert "circles_egress" not in open(df, encoding="utf-8", errors="replace").read(), df


# ── exactly one host, one IPv4 address, port 443 ──
def test_the_stand_in_is_one_host_one_ipv4_address_and_port_443():
    assert eg.stand_in_of("api.anthropic.com=10.213.250.230:443") == ("api.anthropic.com", "10.213.250.230")


@pytest.mark.parametrize("value", [
    "api.anthropic.com=10.213.250.0/24:443",                      # a network
    "api.anthropic.com=10.213.250.230/32:443",                    # a network of one is still a network
    "*.anthropic.com=10.213.250.230:443",                         # a wildcard host
    "api.anthropic.com=*:443",                                    # a wildcard address
    "api.anthropic.com=stand-in.example:443",                     # a host name to dial
    "api.anthropic.com=10.213.250.230:443,10.213.250.231:443",    # a list of addresses
    "api.anthropic.com,api.example.com=10.213.250.230:443",       # a list of hosts
    "api.anthropic.com=10.213.250.230 10.213.250.231:443",        # a list by space
    "api.anthropic.com=[::1]:443",                                # IPv6
    "api.anthropic.com=fe80::1%eth0:443",                         # an IPv6 zone
    "api.anthropic.com=10.213.250.230%eth0:443",                  # a zone on IPv4
    "api.anthropic.com=10.213.250.230:8443",                      # another port
    "api.anthropic.com=10.213.250.230",                           # no port
    "api.anthropic.com=10.213.250.256:443",                       # not an address
    "api.anthropic.com=010.213.250.230:443",                      # leading zeros (octal elsewhere)
    "10.213.250.230:443",                                         # no host
    "API.anthropic.com=10.213.250.230:443",                       # not the host as the allowlist writes it
    "anthropic=10.213.250.230:443",                               # not a dotted name
])
def test_every_other_stand_in_is_refused(value):
    with pytest.raises(ValueError):
        eg.stand_in_of(value)


@pytest.mark.parametrize("argv", [
    [],
    ["--static"],
    ["--static", "--stand-in", "api.anthropic.com=10.213.250.230:443"],                         # not first
    ["--stand-in", "api.anthropic.com=10.213.250.230:443", "--stand-in", "api.example.com=10.213.250.231:443"],
    ["--stand-in", "api.anthropic.com=10.213.250.230:443", "--stand-in=api.example.com=10.213.250.231:443"],
])
def test_exactly_one_stand_in_and_first(argv):
    with pytest.raises(ValueError):
        eg.split_argv(argv)


def _proxy_args(allow):
    return ["--static", "--listen", "127.0.0.1:0", "--stack-net", "10.213.250", "--bearer", "desk-llm-proxy", "/x",
            "--allow", "desk-llm-proxy", *allow]


class _FakeProxy:
    """The proxy module's command line, and a serve() that records what the e2e egress hands it."""
    def __init__(self, events):
        self.events, self.parse_args, self.check = events, cx.parse_args, cx.check
        self.StaticProxy = cx.StaticProxy

    async def serve(self, args):
        self.events.append(("serve", self.StaticProxy))


def test_the_stand_in_host_must_be_the_one_host_desk_llm_proxy_is_allowed():
    for allow in (["api.example.com"], ["api.anthropic.com", "api.example.com"], ["*"]):
        with pytest.raises(SystemExit):
            eg.main(["--stand-in", "api.anthropic.com=10.213.250.230:443", *_proxy_args(allow)], proxy=_FakeProxy([]))
    with pytest.raises(SystemExit):                     # the control-socket mode is cx-egress's, never the e2e's
        eg.main(["--stand-in", "api.anthropic.com=10.213.250.230:443", "--control", "/x", "--stack-net", "10.213.250",
                 "--allow", "desk-llm-proxy", "api.anthropic.com"], proxy=_FakeProxy([]))


def test_it_says_it_is_a_test_before_it_serves(capsys):
    events = []
    fake = _FakeProxy(events)
    assert eg.main(["--stand-in", "api.anthropic.com=10.213.250.230:443", *_proxy_args(["api.anthropic.com"])],
                   proxy=fake) == 0
    err = capsys.readouterr().err
    assert err.startswith("desk-egress: TEST-ONLY resolver: api.anthropic.com -> stand-in 10.213.250.230:443;"), err
    (what, made), = events
    # serve() builds its StaticProxy with the seams: the real class, the stand-in's resolver and connector
    assert what == "serve" and made.func is cx.StaticProxy and set(made.keywords) == {"resolve", "connect"}


# ── the seams ──
def test_the_placeholder_passes_the_proxy_s_own_address_check_and_nothing_else_resolves_or_dials(monkeypatch):
    dialed = []

    async def fake_open(host, port):
        dialed.append((host, port))
        return "r", "w"
    monkeypatch.setattr(eg.asyncio, "open_connection", fake_open)
    assert ipaddress.ip_address(eg.PLACEHOLDER).is_global
    assert not cx.private_address(eg.PLACEHOLDER, cx.stack_network("10.213.250"))
    resolve, connect = eg.seams("api.anthropic.com", "127.0.0.1")

    async def go():
        assert await resolve("api.anthropic.com") == [eg.PLACEHOLDER]
        for other in ("api.example.com", "anthropic.com", "x.api.anthropic.com"):
            with pytest.raises(OSError):
                await resolve(other)
        for addr, port in (("127.0.0.1", 443), (eg.PLACEHOLDER, 80), ("8.8.8.8", 443)):
            with pytest.raises(ConnectionRefusedError):
                await connect(addr, port)
    asyncio.run(go())
    assert dialed == []


def test_the_placeholder_is_dialed_as_the_stand_in(monkeypatch):
    dialed = []

    async def fake_open(host, port):
        dialed.append((host, port))
        return "r", "w"
    monkeypatch.setattr(eg.asyncio, "open_connection", fake_open)
    _, connect = eg.seams("api.anthropic.com", "10.213.250.230")
    assert asyncio.run(connect(eg.PLACEHOLDER, 443)) == ("r", "w") and dialed == [("10.213.250.230", 443)]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
