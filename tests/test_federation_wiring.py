# SPDX-License-Identifier: AGPL-3.0-only
"""Module federation, switched on in the stack, reaches the owner: desk-core, started with what scripts/stack and
stack/compose.yml give it, loads the peers module and answers its routes from federation.

scripts/stack really runs (a stand-in for docker records the environment it would hand over); desk-core's service is
then read from compose with those values, and frontdesk/core.py is started as a process with exactly that environment
and only the mounts the service has, each at the path the service names. STACK_NET is a network of the loopback, so
the fixed addresses of compose are real here: a stand-in federation answers on the one its own service listens on, and
only to the bearer its own service reads. Nothing is filled in for the stack: a setting, a mount or an address that is
missing there is missing here."""
import http.server
import importlib.util
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest
import yaml
from frontdesk_kit import Owner

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE = open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8").read()
PEER = {"fp": "ab" * 32, "state": "verified"}


def _stack_init():
    spec = importlib.util.spec_from_file_location("stack_init_wiring", os.path.join(ROOT, "scripts", "stack-init.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _handed_over(tmp_path, settings: dict) -> dict:
    """The environment scripts/stack gives docker compose for these settings (config/instance.env)."""
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "docker").write_text('#!/bin/sh\n[ "$1 $2" = "compose version" ] && exit 0\nexec env -0\n', encoding="utf-8")
    (fake / "docker").chmod(0o755)
    env_file = tmp_path / "instance.env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in settings.items()), encoding="utf-8")
    r = subprocess.run([os.path.join(ROOT, "scripts", "stack"), "config"], capture_output=True, text=True, check=True,
                       env={"PATH": f"{fake}:{os.environ['PATH']}", "MYBOT_INSTANCE_ENV": str(env_file),
                            "HOME": str(tmp_path)})
    return {**settings, **dict(line.split("=", 1) for line in r.stdout.split("\0") if "=" in line)}


def _interpolated(text: str, values: dict) -> str:
    """compose's ${VAR} and ${VAR:-default}, innermost first."""
    one = lambda m: values.get(m.group(1)) or m.group(2) or ""                # noqa: E731
    while (new := re.sub(r"\$\{([A-Z_][A-Z0-9_]*)(?::[-?]([^{}]*))?\}", one, text)) != text:
        text = new
    return text


class NotStarted(Exception):
    """desk-core stopped, or never listened; its log's end."""


class Stack:
    def __init__(self, tmp_path, modules: str, compose: str = COMPOSE):
        self.tmp, self.data = tmp_path, tmp_path / "data"
        net = f"127.{random.randrange(64, 250)}.{random.randrange(1, 250)}"
        init = _stack_init()
        init.make_desk_dirs(str(self.data), os.getuid(), os.getgid())
        if "federation" in modules.split(","):
            init.make_federation_dirs(str(self.data), os.getuid(), os.getgid())
        Owner(str(self.data / "circles"), components=init.CIRCLES_COMPONENTS)          # circles is set up: a genesis
        self.values = _handed_over(tmp_path, {"STACK_LAYOUT": "hardened", "MODULES": modules, "STACK_NET": net,
                                              "DATA_DIR": str(self.data)})
        self.services = yaml.safe_load(compose)["services"]
        self.asked, self.proc, self.federation = [], None, None

    def env(self, service: str) -> dict:
        return {k: _interpolated(str(v), self.values) for k, v in self.services[service]["environment"].items()}

    def host_path(self, service: str, path: str) -> str:
        """Where a file a container of `service` reads lives on the host, through its mounts."""
        pairs = [_interpolated(v, self.values).split(":")[:2] for v in self.services[service]["volumes"]]
        src, target = max((p for p in pairs if path.startswith(p[1] + "/")), key=lambda p: len(p[1]))
        return src + path[len(target):]

    def start_federation(self):
        """What federation's service listens on and which bearer it takes, both from its own service in compose."""
        env = self.env("federation")
        host, _, port = env["FED_LOCAL_LISTEN"].rpartition(":")
        bearer, asked = open(self.host_path("federation", env["FED_LOCAL_BEARER_FILE"])).read().strip(), self.asked

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                ok = self.headers.get("authorization") == f"Bearer {bearer}"
                asked.append((self.path, ok))
                body = json.dumps({"peers": [PEER]} if ok and self.path == "/v1/peers" else {}).encode()
                if self.path != "/v1/peers":
                    time.sleep(0.2)                            # the receive loop's long poll
                self.send_response(200 if ok else 401)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.federation = http.server.ThreadingHTTPServer((host, int(port)), H)
        threading.Thread(target=self.federation.serve_forever, daemon=True).start()

    def start_desk_core(self):
        """frontdesk/core.py with the service's environment, its command, and a tree of its mounts alone."""
        service, root = self.services["desk-core"], self.tmp / "container"
        for mount in sorted((_interpolated(v, self.values) for v in service["volumes"]), key=lambda v: v.split(":")[1]):
            src, target = mount.split(":")[:2]
            at = root / target.lstrip("/")
            if not at.exists():                                # a mount inside another is already there through it
                at.parent.mkdir(parents=True, exist_ok=True)
                at.symlink_to(src)
        env = self.env("desk-core")
        env["CIRCLES_DIR"] = str(root) + env["CIRCLES_DIR"]
        (entry,) = service["command"]
        self.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "frontdesk", os.path.basename(entry))],
                                     env={"PATH": os.environ["PATH"], **env}, stdout=subprocess.DEVNULL,
                                     stderr=open(self.tmp / "desk-core.log", "w"))
        deadline = time.time() + 30
        while self.owner("GET", "/v1/nothing-here")[0] is None:
            if self.proc.poll() is not None or time.time() > deadline:
                raise NotStarted((self.tmp / "desk-core.log").read_text()[-2000:])
            time.sleep(0.05)

    def owner(self, method: str, path: str):
        """(status, JSON) of an owner route, asked as the gateway asks; None while nothing listens."""
        bearer = (self.data / "circles" / "keys" / "suslik-gateway-desk-core" / "bearer").read_text().strip()
        req = urllib.request.Request(f"http://{self.env('desk-core')['DESK_LISTEN']}{path}", method=method,
                                     headers={"authorization": f"Bearer {bearer}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")
        except OSError:
            return None, {}

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            self.proc.wait(10)
        if self.federation is not None:
            self.federation.shutdown()
            self.federation.server_close()


@pytest.fixture
def stack(tmp_path):
    made = []

    def make(modules, compose=COMPOSE):
        made.append(Stack(tmp_path, modules, compose))
        return made[-1]
    yield make
    for s in made:
        s.stop()


def _peers(s: Stack):
    """What the owner gets for GET /v1/peers, with federation and desk-core up."""
    s.start_federation()
    s.start_desk_core()
    return s.owner("GET", "/v1/peers")


def test_with_the_module_on_the_owner_s_peers_routes_answer_from_federation(stack):
    s = stack("suslik,circles,federation")
    status, body = _peers(s)
    assert status == 200, (status, body)
    assert [p["fp"] for p in body["peers"]] == [PEER["fp"]]
    assert ("/v1/peers", True) in s.asked


def test_with_the_module_off_desk_core_has_no_peers_routes(stack):
    s = stack("suslik,circles")
    s.start_desk_core()
    assert s.owner("GET", "/v1/peers")[0] == 404
    assert not list((s.data / "circles" / "keys" / "federation-local").iterdir())


@pytest.mark.parametrize("what, text, repl, outcome", [
    ("desk-core is not told to load the peers module",
     "      FRONTDESK_PEERS: ${FRONTDESK_PEERS:-}\n      FEDERATION_URL", "      FEDERATION_URL", 404),
    ("desk-core has no bearer for federation",
     "      - ${DATA_DIR}/circles/keys/federation-local:/circles/keys/federation-local:ro\n", "", "federation-local/bearer"),
    ("desk-core has no address for federation", "      FEDERATION_URL: http://${STACK_NET:-10.213.7}.228:8461\n", "",
     "FEDERATION_URL is not set"),
    ("desk-core asks at an address of no service", "FEDERATION_URL: http://${STACK_NET:-10.213.7}.228:8461",
     "FEDERATION_URL: http://${STACK_NET:-10.213.7}.229:8461", 503),
    ("desk-core asks at the wrong port", "FEDERATION_URL: http://${STACK_NET:-10.213.7}.228:8461",
     "FEDERATION_URL: http://${STACK_NET:-10.213.7}.228:8460", 503),
])
def test_a_stack_that_leaves_the_owner_without_peers_is_caught(stack, what, text, repl, outcome):
    """Each way the wiring can be wrong: the owner gets that status, or desk-core stops at start and says why."""
    assert COMPOSE.count(text) == 1, text
    s = stack("suslik,circles,federation", COMPOSE.replace(text, repl))
    if isinstance(outcome, int):
        assert _peers(s)[0] == outcome
    else:
        with pytest.raises(NotStarted, match=outcome):
            _peers(s)


def test_turning_the_module_on_changes_both_services_so_up_recreates_them(tmp_path):
    """`module add` ends in a plain `up -d`, which recreates only a service whose settings changed. desk-core and
    desk-egress read the module's state at start, so it must be part of their settings."""
    (tmp_path / "on").mkdir()
    (tmp_path / "off").mkdir()
    on, off = Stack(tmp_path / "on", "suslik,circles,federation"), Stack(tmp_path / "off", "suslik,circles")
    for service in ("desk-core", "desk-egress"):
        assert on.env(service)["FRONTDESK_PEERS"] == "peers" and off.env(service)["FRONTDESK_PEERS"] == "", service
