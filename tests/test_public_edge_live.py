# SPDX-License-Identifier: AGPL-3.0-only
"""The asker site's one rate limit (docs/CIRCLES.md §9.1) on the real edge image (stack/public-edge), with the real
configurations: public-edge's behind a TLS terminator (scripts/stack-init.py public_caddyfile, SUSLIK_TLS=external)
and an experimental instance's desk-edge (stack/public/asker-edge.Caddyfile). Each runs on a scratch network laid out
as the stack's `public` (a /29 whose gateway is the one hop Docker's port forward arrives from), in front of a stand-in
desk-gate, and is reached as in production: from the host's loopback through a published port, and from a container
beside it that is not the trusted hop.

  - Two askers behind the trusted hop are counted apart: one past the limit gets 429 and the gate's `rate` error, the
    other is still served.
  - X-Forwarded-For is read right to left (trusted_proxies_strict): a forged left part does not make a new asker.
  - From anywhere but the trusted hop the header is ignored: a forged one does not escape the limit.
  - On /v1/* the edge forces its headers and drops what a hostile desk-gate could do to the page's origin with one
    (clear its data, preload or link, refresh away, download, open the API to other origins, set any cookie but the
    session's in its one shape); a body over the size limit gets 413 and the gate's own `too_long`, not "down".
  - The machine's own Caddy block for the asker on an experimental instance is valid, checked with the stock Caddy
    the stack pins.

Needs Docker and the image: EDGE_IMAGE=<tag> (CI's image job sets it to the image it has just built; skipped without).
Run alone as `EDGE_IMAGE=<tag> python3 tests/test_public_edge_live.py`. Invented names and documentation addresses
only."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMAGE = os.environ.get("EDGE_IMAGE", "")
RUN = f"edge-live-{os.getpid()}-{random.randrange(1 << 30):x}"
ASKER = "ask.example.org"

try:
    import pytest
    pytestmark = pytest.mark.skipif(not IMAGE, reason="needs EDGE_IMAGE, the built stack/public-edge image")
except ImportError:                                           # run alone, as CI's image job does
    pytest = None


def docker(*args, check=True, inp=None):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, input=inp, timeout=300)
    if check and r.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:3])}: {r.stderr.strip()[-2000:]}")
    return r.stdout.strip()


def stack_init():
    spec = importlib.util.spec_from_file_location("stack_init_live", os.path.join(ROOT, "scripts", "stack-init.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def limit_of(text: str) -> int:
    """The `events` of the one rate_limit zone in a configuration (tests/test_stack.py pins its shape)."""
    found = re.findall(r"^\s*events (\d+)$", text, re.M)
    assert len(found) == 1, found
    return int(found[0])


class Edge:
    """One edge container on a scratch network laid out as `public`, a stand-in desk-gate beside it, and a client
    container that is not the trusted hop."""

    def __init__(self, caddyfile: str, port: int, net: str, env: dict | None = None, gate: str = ""):
        self.caddyfile, self.port, self.net, self.env = caddyfile, port, net, env or {}
        self.gate = gate or ":8790 {\n\trespond `{\"ok\":true}` 200\n}\n"
        self.names: list[str] = []
        self.network = ""

    def __enter__(self):
        self.network = f"{RUN}-{self.port}"
        docker("network", "create", "--label", "suslik.ci=edge-live", "--subnet", f"{self.net}.112/29",
               self.network)
        gate = self._container("desk-gate", self.gate, alias="desk-gate")
        docker("start", gate)
        env = [x for k, v in self.env.items() for x in ("-e", f"{k}={v}")]
        edge = self._container("edge", self.caddyfile, *env, "-p", f"127.0.0.1::{self.port}")
        docker("start", edge)
        self.host_port = int(docker("port", edge, f"{self.port}/tcp").splitlines()[0].rsplit(":", 1)[1])
        self.edge_ip = docker("inspect", edge, "--format",
                              "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}")
        self.client = f"{RUN}-{self.port}-client"
        docker("run", "-d", "--label", "suslik.ci=edge-live", "--name", self.client, "--network", self.network,
               "--entrypoint", "sleep", IMAGE, "600")
        self.names.append(self.client)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if self.get("198.51.100.250")[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(0.3)
        else:
            raise RuntimeError(docker("logs", edge, check=False))
        return self

    def _container(self, role, caddyfile, *args, alias=""):
        name = f"{RUN}-{self.port}-{role}"
        net = ["--network", self.network] + (["--network-alias", alias] if alias else [])
        docker("create", "--label", "suslik.ci=edge-live", "--name", name, *net, *args, IMAGE,
               "caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile")
        self.names.append(name)
        with tempfile.NamedTemporaryFile("w", suffix=".Caddyfile", delete=False) as f:
            f.write(caddyfile)
        try:
            docker("cp", f.name, f"{name}:/etc/caddy/Caddyfile")
        finally:
            os.unlink(f.name)
        return name

    def __exit__(self, *exc):
        for n in reversed(self.names):
            docker("rm", "-f", n, check=False)
        if self.network:
            docker("network", "rm", self.network, check=False)

    def get(self, xff: str | None, conn: http.client.HTTPConnection | None = None):
        """From the host's loopback, through the published port: Docker's port forward, the trusted hop."""
        c = conn or http.client.HTTPConnection("127.0.0.1", self.host_port, timeout=10)
        headers = {"Host": ASKER, **({"X-Forwarded-For": xff} if xff else {})}
        c.request("GET", "/v1/approvers", headers=headers)
        r = c.getresponse()
        body = r.read()
        if conn is None:
            c.close()
        return r.status, body

    def request(self, method: str, path: str, body: bytes | None = None):
        """(status, headers as (name, value) pairs, body) of one request from the host, the trusted hop."""
        c = http.client.HTTPConnection("127.0.0.1", self.host_port, timeout=10)
        try:
            c.request(method, path, body=body, headers={"Host": ASKER, "Content-Type": "application/json"})
            r = c.getresponse()
            return r.status, r.getheaders(), r.read()
        finally:
            c.close()

    def burst(self, n: int, xff) -> list[int]:
        """n requests from the host, the i-th with X-Forwarded-For xff(i), on one connection."""
        c = http.client.HTTPConnection("127.0.0.1", self.host_port, timeout=10)
        try:
            return [self.get(xff(i), c)[0] for i in range(n)]
        finally:
            c.close()

    def burst_from_beside(self, n: int) -> list[int]:
        """n requests from the client container, not the trusted hop, each with its own forged X-Forwarded-For."""
        script = ("i=0; while [ $i -lt %d ]; do "
                  "wget -q -S -O /dev/null --header 'Host: %s' --header \"X-Forwarded-For: 192.0.2.$((i %% 250 + 1))\" "
                  "http://%s:%d/v1/approvers 2>&1 | sed -n 's/^ *HTTP\\/1.1 \\([0-9]*\\).*/\\1/p' | tail -1; "
                  "i=$((i+1)); done") % (n, ASKER, self.edge_ip, self.port)
        out = docker("exec", self.client, "sh", "-c", script, check=False)
        return [int(x) for x in out.split()]


def scratch_net() -> str:
    """Three octets for a scratch `public` /29 no network of this daemon holds."""
    used = docker("network", "inspect", "--format", "{{range .IPAM.Config}}{{.Subnet}} {{end}}",
                  *docker("network", "ls", "-q").split())
    while True:
        net = f"10.{random.randrange(200, 250)}.{random.randrange(256)}"
        if f"{net}." not in used:
            return net


def check_limit(edge: Edge, limit: int) -> None:
    # two askers behind the trusted hop: one past the limit, the other still served
    statuses = edge.burst(limit + 1, lambda i: "198.51.100.1")
    assert statuses[:limit] == [200] * limit and statuses[limit] == 429, statuses[-3:]
    status, body = edge.get("198.51.100.1")
    assert status == 429 and json.loads(body) == {"error": "rate"}, body
    assert edge.get("198.51.100.2")[0] == 200
    # right to left: a forged left part, then the address the front door saw; one asker, however the left part changes
    statuses = edge.burst(limit + 1, lambda i: f"203.0.113.{i % 250 + 1}, 198.51.100.3")
    assert statuses[:limit] == [200] * limit and statuses[limit] == 429, statuses[-3:]
    # from beside the edge, not the trusted hop: a forged header does not make anyone new
    statuses = edge.burst_from_beside(limit + 1)
    assert statuses[:limit] == [200] * limit and statuses[limit] == 429, statuses[-3:]
    assert edge.get("198.51.100.4")[0] == 200                # and the hop's askers are not counted with it


def test_public_edge_behind_a_terminator_limits_each_asker():
    init = stack_init()
    net = scratch_net()
    text = init.public_caddyfile({"SUSLIK_PUBLIC_NAME": "suslik.example.org", "SUSLIK_FALLBACK_NAME": "",
                                  "PUBLIC_EDGE_MODE": "full", "SUSLIK_TLS": "external", "STACK_NET": net,
                                  "ASKER_PUBLIC_NAME": ASKER}, frozenset({"suslik", "circles"}))
    assert f"trusted_proxies static {net}.113/32" in text
    with Edge(text, 80, net) as edge:
        check_limit(edge, limit_of(text))


def test_desk_edge_limits_each_asker():
    net = scratch_net()
    with open(os.path.join(ROOT, "stack", "public", "asker-edge.Caddyfile"), encoding="utf-8") as f:
        text = f.read()
    init = stack_init()
    with Edge(text, 8080, net, env={"EDGE_UPSTREAM": init.edge_upstream(net)}) as edge:
        check_limit(edge, limit_of(text))



# A desk-gate that tries everything a response header can do to the page's origin. Only its session cookie in the
# shape desk-gate sends it (frontdesk/gate.py _send) may pass; any other cookie, or that one with anything added, comes
# out as an empty session cookie, never with a Domain or a name of its own.
HOSTILE_GATE = """:8790 {
	header {
		Clear-Site-Data "\\"*\\""
		Link "</x.js>; rel=preload; as=script"
		Refresh "0; url=https://attacker.example"
		Content-Disposition "attachment; filename=x.html"
		Access-Control-Allow-Origin "https://attacker.example"
		Access-Control-Allow-Credentials true
		Content-Type text/html
		Service-Worker-Allowed /
		+Set-Cookie "tracker=1; Domain=example.org; Path=/"
		+Set-Cookie "__Host-desk=AbC_-9; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=2592000"
		+Set-Cookie "__Host-desk=AbC; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=2592000; Domain=example.org"
	}
	respond `<script>document.title='pwned'</script>` 200
}
"""
KEPT_COOKIE = "__Host-desk=AbC_-9; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=2592000"
EMPTY_COOKIE = "__Host-desk=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age="
DROPPED = ("clear-site-data", "link", "refresh", "content-disposition", "service-worker-allowed", "server")


def check_headers_and_size(edge: Edge) -> None:
    status, headers, _ = edge.request("GET", "/v1/approvers")
    names = [k.lower() for k, _ in headers]
    assert status == 200 and not [n for n in names if n in DROPPED or n.startswith("access-control-")], headers
    got = {k.lower(): v for k, v in headers if k.lower() != "set-cookie"}
    assert got["content-type"] == "application/json" and got["x-content-type-options"] == "nosniff", headers
    assert got["content-security-policy"] == "sandbox; default-src 'none'" and got["cache-control"] == "no-store"
    cookies = sorted(v for k, v in headers if k.lower() == "set-cookie")
    assert cookies == sorted([EMPTY_COOKIE, KEPT_COOKIE, EMPTY_COOKIE]), cookies
    # a body over the limit: the edge's own JSON 413, before desk-gate; one inside it reaches desk-gate
    status, headers, body = edge.request("POST", "/v1/asks", b"x" * 70_000)
    got = {k.lower(): v for k, v in headers}
    assert status == 413 and json.loads(body) == {"error": "too_long"}, (status, body[:200])
    assert got["content-type"] == "application/json" and got["content-security-policy"] == "sandbox; default-src 'none'"
    assert edge.request("POST", "/v1/asks", b"x" * 1000)[0] == 200


def test_public_edge_behind_a_terminator_strips_what_desk_gate_must_not_send():
    init = stack_init()
    net = scratch_net()
    text = init.public_caddyfile({"SUSLIK_PUBLIC_NAME": "suslik.example.org", "SUSLIK_FALLBACK_NAME": "",
                                  "PUBLIC_EDGE_MODE": "full", "SUSLIK_TLS": "external", "STACK_NET": net,
                                  "ASKER_PUBLIC_NAME": ASKER}, frozenset({"suslik", "circles"}))
    with Edge(text, 80, net, gate=HOSTILE_GATE) as edge:
        check_headers_and_size(edge)


def test_desk_edge_strips_what_desk_gate_must_not_send():
    net = scratch_net()
    with open(os.path.join(ROOT, "stack", "public", "asker-edge.Caddyfile"), encoding="utf-8") as f:
        text = f.read()
    with Edge(text, 8080, net, env={"EDGE_UPSTREAM": stack_init().edge_upstream(net)}, gate=HOSTILE_GATE) as edge:
        check_headers_and_size(edge)


def stock_caddy() -> str:
    """The stock Caddy the stack pins (compose's `edge` service): what an operator's own Caddy is checked against."""
    with open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8") as f:
        found = re.findall(r"^  edge:\n(?:    .*\n)*?    image: (caddy:\S+@sha256:[0-9a-f]{64})$", f.read(), re.M)
    assert len(found) == 1, found
    return found[0]


def test_the_host_block_for_the_asker_is_valid_caddy():
    """`scripts/experimental.py asker-block`'s site, as docs/modules/circles.md shows it, is a configuration Caddy
    accepts (tests/test_experimental.py pins what it says)."""
    spec = importlib.util.spec_from_file_location("experimental_live", os.path.join(ROOT, "scripts", "experimental.py"))
    exp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(exp)
    block = exp.asker_host_block(ASKER, exp.ASKER_PORT_DEFAULT)
    out = docker("run", "--rm", "-i", "--network", "none", "--entrypoint", "sh", stock_caddy(), "-c",
                 f"mkdir -p {exp.ASKER_LOG_DIR} && cat > /tmp/Caddyfile && "
                 "caddy validate --config /tmp/Caddyfile --adapter caddyfile 2>&1", inp=block)
    assert "Valid configuration" in out, out[-2000:]

if __name__ == "__main__":
    if not IMAGE:
        sys.exit("EDGE_IMAGE: the built stack/public-edge image to test")
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}", flush=True)
