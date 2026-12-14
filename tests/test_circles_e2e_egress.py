# SPDX-License-Identifier: AGPL-3.0-only
"""The circles end-to-end run's one seam: tests/e2e/circles_egress.py, desk-egress with a stand-in model provider.

It must stay a test's: only the e2e run's compose override mounts it; compose.yml and every overlay run desk-egress
from stack/cxegress/proxy.py and never name it; no image's build context takes it in. And it admits exactly one host
name, one IPv4 address and port 443, and says at start that it is a test."""
import asyncio
import fnmatch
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


def _builds():
    """(context, Dockerfile) of every image: compose, its overlays, the release's image list."""
    out = set()
    for rel in _compose_files():
        doc = yaml.load(open(os.path.join(ROOT, rel), encoding="utf-8"), Loader=yaml.BaseLoader) or {}
        for svc in (doc.get("services") or {}).values():
            b = svc.get("build") if isinstance(svc, dict) else None
            if b:
                b = {"context": b} if isinstance(b, str) else b
                ctx = re.sub(r"\$\{[A-Z_]+:-([^}]*)\}", r"\1", b["context"])
                out.add((ctx, os.path.join(ctx, b.get("dockerfile") or "Dockerfile")))
    pins = _load("pins_for_e2e", os.path.join("scripts", "pins.py"))
    out |= {(i["context"], os.path.join(i["context"], i["dockerfile"])) for i in pins.build_matrix()}
    return {(os.path.normpath(c), os.path.normpath(d)) for c, d in out}


def takes_in(ctx: str, dockerfile: str, rel: str) -> list[str]:
    """Why a build of `dockerfile` with context `ctx` (both relative to ROOT) could carry the file `rel`; [] if it
    cannot. Outside the context it cannot. Inside it (a context at the repository root) the Dockerfile's own
    dockerignore must exclude everything (`*`) and re-include nothing `rel` matches, and every COPY or ADD from the
    context must name literal paths, none of them `rel` or a directory above it."""
    if os.path.commonpath([os.path.join(ROOT, ctx), os.path.join(ROOT, rel)]) != os.path.normpath(os.path.join(ROOT, ctx)):
        return []
    why = []
    ignore = os.path.join(ROOT, dockerfile + ".dockerignore")
    if not os.path.exists(ignore):
        ignore = os.path.join(ROOT, ctx, ".dockerignore")
    pats = [ln.strip() for ln in open(ignore, encoding="utf-8")] if os.path.exists(ignore) else []
    pats = [p for p in pats if p and not p.startswith("#")]
    inner = os.path.relpath(os.path.join(ROOT, rel), os.path.join(ROOT, ctx))
    if pats[:1] != ["*"]:
        why.append(f"{ctx}: its dockerignore does not start by excluding everything")
    why += [f"{ctx}: its dockerignore lets {p[1:]} in" for p in pats if p.startswith("!") and
            any(fnmatch.fnmatch(part, p[1:].rstrip("/")) for part in _prefixes(inner))]
    for line in open(os.path.join(ROOT, dockerfile), encoding="utf-8"):
        f = line.split()
        if f[:1] not in (["COPY"], ["ADD"]) or any(a.startswith("--from") for a in f):
            continue
        for src in [a for a in f[1:-1] if not a.startswith("--")]:
            src = os.path.normpath(src.lstrip("/"))
            if any(c in src for c in "*?[") or src == "." or inner == src or inner.startswith(src + "/"):
                why.append(f"{dockerfile}: {line.strip()}")
    return why


def _prefixes(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]


def test_no_image_takes_the_e2e_egress_in():
    """No build can carry the file, whatever its context: a context outside tests/e2e/ cannot, and the one at the
    repository root (the keyring's) lets in only what its dockerignore names and its Dockerfile copies."""
    builds = _builds()
    assert len(builds) >= 10 and (".", "keyring/Dockerfile") in builds, builds
    assert [w for c, d in sorted(builds) for w in takes_in(c, d, ENTRY)] == []
    for df in glob.glob(os.path.join(ROOT, "**", "Dockerfile*"), recursive=True):
        if "node_modules" not in df:
            assert "circles_egress" not in open(df, encoding="utf-8", errors="replace").read(), df


@pytest.mark.parametrize("ignore, copy, caught", [
    (None, "COPY keyring/krstore.py ./", "dockerignore does not start"),
    ("*\n!keyring/*.py\n", "COPY keyring/krstore.py ./", None),
    ("*\n!tests\n", "COPY keyring/krstore.py ./", "lets tests in"),
    ("*\n!tests/e2e/*.py\n", "COPY keyring/krstore.py ./", "lets tests/e2e/*.py in"),
    ("*\n", "COPY . ./", "COPY . ./"),
    ("*\n", "COPY tests/ ./", "COPY tests/ ./"),
    ("*\n", "COPY tests/e2e/*.py ./", "COPY tests/e2e/*.py ./"),
    ("*\n", "COPY tests/e2e/circles_egress.py ./", "COPY tests/e2e/circles_egress.py ./"),
    ("*\n", "COPY --from=build tests/e2e/circles_egress.py /app/", None),     # another stage's file, not the context's
])
def test_a_root_context_is_read_through_its_dockerignore_and_copies(tmp_path, monkeypatch, ignore, copy, caught):
    monkeypatch.setitem(globals(), "ROOT", str(tmp_path))
    (tmp_path / "img").mkdir()
    (tmp_path / "img" / "Dockerfile").write_text(f"FROM scratch\n{copy}\n")
    if ignore is not None:
        (tmp_path / "img" / "Dockerfile.dockerignore").write_text(ignore)
    why = takes_in(".", "img/Dockerfile", ENTRY)
    assert (caught is None and why == []) or (caught and any(caught in w for w in why)), why
    assert takes_in("img", "img/Dockerfile", ENTRY) == []          # a context beside tests/ never holds it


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
