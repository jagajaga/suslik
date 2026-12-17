# SPDX-License-Identifier: AGPL-3.0-only
"""From the app to the front desk: a signed-in device's request, through the real gateway (suslik/src/main.js), to the
real desk-core, for every route in the gateway's own list (CIRCLES_ROUTES). Both run as processes with exactly what the
stack gives them: scripts/stack's environment, their services in stack/compose.yml, and the directories and bearers of
`scripts/stack-init.py --front-desk`. So an address, a key file or a route only one side knows fails here by name.

A route counts as reached when desk-core's own log names it: whatever it then answers (a refusal of an empty body, an
ask that is not there) is its own rule. 404 for a front desk that is off, a refused bearer or no connection is not."""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest
from stack_env import ROOT, env_file, filled, handed_over, service

pytest.importorskip("core_desk", reason="desk-core (frontdesk/core_desk.py) is not in this tree")
if not sys.platform.startswith("linux"):
    pytest.skip("the services' own addresses need Linux's 127.0.0.0/8", allow_module_level=True)

from frontdesk_kit import Owner  # noqa: E402

GATEWAY = os.path.join(ROOT, "suslik")
NODE_ROUTES = "import('./src/circles-proxy.js').then((m) => console.log(JSON.stringify(m.CIRCLES_ROUTES)))"


def _load(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _totp(uri: str) -> str:
    secret = urllib.parse.parse_qs(urllib.parse.urlsplit(uri).query)["secret"][0]
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    d = hmac.new(key, struct.pack(">Q", int(time.time()) // 30), hashlib.sha1).digest()
    at = d[-1] & 15
    return f"{(struct.unpack('>I', d[at:at + 4])[0] & 0x7FFFFFFF) % 10 ** 6:06d}"


def _ask(url: str, method: str = "GET", body=None, token: str = "", timeout=30) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"content-type": "application/json"} if data else {})
    if token:
        req.add_header("authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


@pytest.fixture(scope="module")
def gateway_dir(tmp_path_factory) -> str:
    """suslik/ with its locked packages: the checkout's when they are installed, else a copy with them."""
    if not shutil.which("node"):
        pytest.skip("the gateway needs node")
    if os.path.isdir(os.path.join(GATEWAY, "node_modules", "fastify")):
        return GATEWAY
    at = tmp_path_factory.mktemp("gateway") / "suslik"
    shutil.copytree(GATEWAY, at, ignore=shutil.ignore_patterns("node_modules", "meetings", "test", "data", "keys"))
    r = subprocess.run(["npm", "ci", "--omit=dev", "--ignore-scripts", "--prefer-offline", "--no-audit", "--no-fund"],
                       cwd=at, capture_output=True, text=True, timeout=240)
    assert r.returncode == 0, f"npm ci: {r.stderr[-1500:]}"
    return str(at)


@pytest.fixture(scope="module")
def routes(gateway_dir) -> list[tuple[str, str]]:
    r = subprocess.run(["node", "-e", NODE_ROUTES], cwd=gateway_dir, capture_output=True, text=True, check=True)
    out = [(m.upper(), path) for m, path, *_ in json.loads(r.stdout)]
    assert len(out) > 40 and len(set(out)) == len(out)
    return out


class Installation:
    """One invented installation, the front desk on or off as its settings say, and the processes it runs."""

    def __init__(self, tmp, gateway_dir: str, **settings):
        self.tmp, self.gateway_dir, self.procs, self.token = tmp, gateway_dir, {}, ""
        self.data = tmp / "data"
        self.settings = {
            "STACK_LAYOUT": "hardened", "MODULES": "suslik", "DATA_DIR": str(self.data), "SUSLIK_APP_RELEASES": "off",
            "STACK_NET": f"127.{os.getpid() % 200 + 20}.{time.monotonic_ns() // 1000 % 250 + 1}", "VAULT_HOST_DIR": str(tmp / "vault"),
            "ASKER_PUBLIC_NAME": "ask.example.test", "PROJECT_ROOT": ROOT, "COMPOSE_PROJECT_NAME": "invented",
            "OWNER_NAME": "Alex", "OPENCLAW_CONFIG_DIR": str(tmp / "assistant"), "STATE_DIR": str(tmp / "state"),
            "SETUP_STATE_DIR": str(tmp / "setup"), **settings}
        for d in ("vault", "data/suslik/data", "data/suslik/keys"):
            os.makedirs(tmp / d)
        self.env, self.args = handed_over(tmp, self.settings)

    def stack_init(self, *args: str) -> subprocess.CompletedProcess:
        fake = self.tmp / "docker-28"
        fake.mkdir(exist_ok=True)
        (fake / "docker").write_text("#!/bin/sh\necho 28.0.1\n")
        (fake / "docker").chmod(0o755)
        return subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "stack-init.py"), *args], capture_output=True,
                              text=True, env={"PATH": f"{fake}:{os.environ['PATH']}", "HOME": str(self.tmp),
                                              "MYBOT_INSTANCE_ENV": env_file(self.tmp / "instance.env", self.settings)})

    def as_run(self, name: str) -> dict:
        """The service's environment, each path in it where its mount is on this machine."""
        s = service(name, self.args)
        mounts = {}
        for v in s.get("volumes") or []:
            src, dst = filled(v, self.env).split(":")[:2]
            mounts[dst] = os.path.join(ROOT, src[2:]) if src.startswith("./") else src
        out = {}
        for k, v in s["environment"].items():
            v = filled(v, self.env)
            top = max((d for d in mounts if v == d or v.startswith(d + "/")), key=len, default=None)
            out[k] = v if top is None else mounts[top] + v[len(top):]
        return out

    def start(self, name: str, argv: list[str], cwd: str, env: dict, up) -> None:
        log = self.tmp / f"{name}.log"
        with open(log, "ab") as f:
            self.procs[name] = subprocess.Popen(argv, cwd=cwd, stdout=f, stderr=f, env={"PATH": os.environ["PATH"],
                                                "HOME": str(self.tmp), "PYTHONDONTWRITEBYTECODE": "1", **env})
        end = time.monotonic() + 60
        while True:
            assert self.procs[name].poll() is None and time.monotonic() < end, f"{name}:\n{self.said(name)[-3000:]}"
            try:
                up()
                return
            except OSError:
                time.sleep(0.1)

    def said(self, name: str) -> str:
        return (self.tmp / f"{name}.log").read_text(errors="replace")

    def desk_core(self) -> None:
        # CIRCLES_DIR is made of one mount per directory: here the whole of DATA_DIR/circles
        # (tests/test_circles_mounts.py holds desk-core to its mounts)
        env = {**self.as_run("desk-core"), "CIRCLES_DIR": str(self.data / "circles")}
        host, port = env["DESK_LISTEN"].rsplit(":", 1)
        self.start("desk-core", [sys.executable, "core.py"], os.path.join(ROOT, "frontdesk"), env,
                   lambda: socket.create_connection((host, int(port)), 1).close())

    def gateway(self) -> None:
        self.port, internal = _free_port(), _free_port()
        env = {**self.as_run("suslik-gateway"), "HOST": "127.0.0.1", "PORT": str(self.port),
               "SUSLIK_INTERNAL_PORT": str(internal), "SUSLIK_BOT_PORT": str(_free_port()), "SUSLIK_BOT_HOST": "127.0.0.1",
               "SUSLIK_DATA_DIR": str(self.data / "suslik" / "data"), "OPENCLAW_URL": "ws://127.0.0.1:9/",
               "SUSLIK_SECRET_KEY": os.urandom(32).hex()}                        # what secrets.env gives it, made up
        self.start("gateway", ["node", "src/main.js"], self.gateway_dir, env,
                   lambda: socket.create_connection(("127.0.0.1", internal), 1).close())
        code, owner = _ask(f"http://127.0.0.1:{internal}/internal/setup/owner", "POST", {})
        assert code == 200, (code, self.said("gateway")[-2000:])
        code, r = _ask(f"http://127.0.0.1:{self.port}/api/v1/auth/login", "POST",
                       {"username": owner["username"], "password": owner["password"], "totp": _totp(owner["totp_uri"])})
        assert code == 200, r
        self.token = r["token"]

    def app(self, method: str, route: str) -> tuple[int, dict]:
        """The app's request for a route, its :params filled in."""
        path = re.sub(r":(\w+)", lambda m: "ab" * 16 if m[1] in ("key", "fp") else "ak_ABCDEFGHIJKLMNOP", route)
        return _ask(f"http://127.0.0.1:{self.port}{path}", method, None if method == "GET" else {}, self.token)

    def stop(self, *names: str) -> None:
        for name in names or list(self.procs):
            p = self.procs.pop(name)
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


@pytest.fixture(scope="module")
def on(tmp_path_factory, gateway_dir):
    inst = Installation(tmp_path_factory.mktemp("on"), gateway_dir, MODULES="suslik,circles")
    try:
        made = inst.stack_init("--front-desk")
        assert made.returncode == 0, made.stderr
        init = _load("stack_init_reach", "scripts/stack-init.py")
        Owner(str(inst.data / "circles"), components=init.CIRCLES_COMPONENTS)               # circles is set up
        inst.desk_core()
        inst.gateway()
        yield inst
    finally:
        inst.stop()


def _reached(inst: Installation) -> set[tuple[str, str]]:
    """(method, desk-core's own pattern as the gateway writes it) of every request desk-core logged."""
    return {(m, re.sub(r"\{\w+\}|:\w+", ":", p)) for m, p in re.findall(r" desk: ([A-Z]+) (/v1/\S+) \d+$",
                                                                       inst.said("desk-core"), re.M)}


def _as_desk(route: str) -> str:
    return re.sub(r":\w+", ":", route.replace("/api/v1/", "/v1/"))


def test_every_route_of_the_gateway_reaches_desk_core(on, routes):
    answers = {(m, r): on.app(m, r) for m, r in routes}
    down = {k: a for k, a in answers.items() if a[0] in (401, 500, 502, 503)}
    assert down == {}, on.said("gateway")[-1500:]
    got = _reached(on)
    missing = sorted((m, r) for m, r in routes if (m, _as_desk(r)) not in got)
    # federation is off here: exactly its module's routes are not there, and desk-core says so
    peers = _load("peers_routes", "frontdesk/peers.py").ROUTES
    assert [(m, _as_desk(r)) for m, r in missing] == sorted((m, re.sub(r"\{\w+\}|:\w+", ":", p)) for m, p, _ in peers)
    assert {answers[k][1].get("code") for k in missing} == {"not_found"}


def test_the_lists_are_the_desk_s_own(on):
    code, body = on.app("GET", "/api/v1/asks")
    assert code == 200 and body["cards"] == [] and body["words"], body


def _all_say_down(inst: Installation, routes) -> None:
    said = {(m, r): inst.app(m, r) for m, r in routes}
    assert {k: a for k, a in said.items() if (a[0], a[1].get("code")) != (503, "desk_down")} == {}
    assert all(a[1]["error"] and not a[1].keys() - {"error", "code"} for a in said.values())      # no list, no asks


def test_a_bearer_desk_core_refuses_is_the_desk_down_and_no_sign_out(on, routes):
    copy = on.data / "suslik" / "keys" / os.path.basename(on.as_run("suslik-gateway")["SUSLIK_DESK_BEARER_FILE"])
    real = copy.read_text()
    try:
        copy.write_text("x" * 43)
        _all_say_down(on, routes)
        assert "desk-core refused the gateway's bearer" in on.said("gateway")
        copy.unlink()
        _all_say_down(on, routes[:3])
    finally:
        copy.write_text(real)
    assert on.app("GET", "/api/v1/asks")[0] == 200                  # read anew for each request: no restart
    assert real.strip() not in on.said("gateway") + on.said("desk-core")


def test_while_the_front_desk_does_not_run_every_route_says_so(on, routes):
    on.stop("desk-core")
    try:
        _all_say_down(on, routes)
    finally:
        on.desk_core()
    assert on.app("GET", "/api/v1/asks")[0] == 200


def test_with_circles_off_every_route_is_not_found(tmp_path, gateway_dir, routes):
    inst = Installation(tmp_path, gateway_dir)
    assert inst.as_run("suslik-gateway")["SUSLIK_DESK_URL"] == ""
    try:
        inst.gateway()
        said = {(m, r): inst.app(m, r) for m, r in routes}
        assert {k: a for k, a in said.items() if a != (404, {"error": "Not found"})} == {}
    finally:
        inst.stop()


@pytest.mark.parametrize("head,status", [
    ("Authorization: Bearer wrong\r\nContent-Length: %d", 401), (f"Authorization: Bearer {'b' * 43}\r\nContent-Length: 99999999", 413),
    (f"Authorization: Bearer {'b' * 43}\r\nTransfer-Encoding: chunked", 411)])
def test_a_body_the_front_desk_did_not_read_is_never_the_next_request(head, status):
    """The gateway keeps its connections: what is left of one request must not be read as another."""
    H, asked = _load("fdhttp_reach", "frontdesk/fdhttp.py"), []
    router = H.Router()
    router.add("POST", "/v1/x", lambda q: asked.append(q["method"]) or (200, {}))
    srv = H.serve(router, "127.0.0.1", 0, "b" * 43, "t")
    body = f"POST /v1/x HTTP/1.1\r\nHost: h\r\nAuthorization: Bearer {'b' * 43}\r\nContent-Length: 0\r\n\r\n"
    try:
        with socket.create_connection(srv.server_address, 5) as s:
            s.sendall(f"POST /v1/x HTTP/1.1\r\nHost: h\r\n{head % len(body) if '%d' in head else head}\r\n\r\n{body}".encode())
            got = b""
            while chunk := s.recv(65536):
                got += chunk
    except ConnectionResetError:
        pass                                                    # closed with the rest still unread
    finally:
        srv.shutdown()
    assert got.startswith(f"HTTP/1.1 {status} ".encode()) and got.count(b"HTTP/1.1 ") == 1 and asked == []
