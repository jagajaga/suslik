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
        self.init = init = _stack_init()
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

    def egress_clients(self) -> list:
        """The clients desk-egress's own command would give the proxy, with its environment and mounts."""
        service = self.services["desk-egress"]
        script = _interpolated(service["command"][2], self.values).replace("$$", "$")
        for bearer in re.findall(r"/bearers/[a-z-]+/bearer", script):
            script = script.replace(bearer, self.host_path("desk-egress", bearer))
        script = script.replace("exec python3 stack/cxegress/proxy.py", "printf '%s\\n'")
        argv = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True,
                              env={"PATH": os.environ["PATH"], **self.env("desk-egress")}).stdout.splitlines()
        return [argv[i + 1] for i, a in enumerate(argv) if a == "--bearer"]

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


@pytest.mark.parametrize("what, text, repl, status", [
    ("desk-core is not told to load the peers module",
     "      FRONTDESK_PEERS: ${FRONTDESK_PEERS:-}\n      FEDERATION_URL", "      FEDERATION_URL", 404),
    ("desk-core has no bearer for federation",
     "      - ${DATA_DIR}/circles/keys/federation-local:/circles/keys/federation-local:ro\n", "", 503),
    ("desk-core has no address for federation", "      FEDERATION_URL: http://${STACK_NET:-10.213.7}.228:8461\n", "", 503),
    ("desk-core asks at an address of no service", "FEDERATION_URL: http://${STACK_NET:-10.213.7}.228:8461",
     "FEDERATION_URL: http://${STACK_NET:-10.213.7}.229:8461", 503),
    ("desk-core asks at the wrong port", "FEDERATION_URL: http://${STACK_NET:-10.213.7}.228:8461",
     "FEDERATION_URL: http://${STACK_NET:-10.213.7}.228:8460", 503),
])
def test_a_stack_that_leaves_the_owner_without_peers_is_caught(stack, what, text, repl, status):
    """Each way the wiring can be wrong, and what the owner gets: never a 200, and never a front desk that is down."""
    assert COMPOSE.count(text) == 1, text
    assert _peers(stack("suslik,circles,federation", COMPOSE.replace(text, repl)))[0] == status


def test_without_federation_s_bearer_the_front_desk_stays_up_and_the_peers_come_back_with_it(stack):
    """MODULES set by hand and `up` without stack-init: the bearer is not there. Only connected Susliks are down, and
    they come back once it is, with desk-core still running."""
    s = stack("suslik,circles,federation")
    bearer = s.data / "circles" / "keys" / "federation-local" / "bearer"
    s.start_federation()
    kept = bearer.read_text()
    for held in ("", "too-short"):
        bearer.write_text(held)
        if s.proc is None:
            s.start_desk_core()
        status, body = s.owner("GET", "/v1/peers")
        assert status == 503 and "module add federation" in body["error"], (status, body)
        assert s.owner("GET", "/v1/asks")[0] == 200                          # the front desk itself
    bearer.write_text(kept)
    assert s.owner("GET", "/v1/peers")[0] == 200 and s.proc.poll() is None


def test_turning_the_module_off_takes_its_routes_and_its_way_out_though_its_bearers_stay(stack):
    s = stack("suslik,circles")
    s.init.make_federation_dirs(str(s.data), os.getuid(), os.getgid())       # left from when it was on
    s.start_desk_core()
    assert s.owner("GET", "/v1/peers")[0] == 404
    assert "federation" not in s.egress_clients()


def test_turning_the_module_on_gives_federation_its_way_out(stack):
    assert "federation" in stack("suslik,circles,federation").egress_clients()


def test_turning_the_module_on_changes_both_services_so_up_recreates_them(tmp_path):
    """`module add` ends in a plain `up -d`, which recreates only a service whose settings changed. desk-core and
    desk-egress read the module's state at start, so it must be part of their settings."""
    (tmp_path / "on").mkdir()
    (tmp_path / "off").mkdir()
    on, off = Stack(tmp_path / "on", "suslik,circles,federation"), Stack(tmp_path / "off", "suslik,circles")
    for service in ("desk-core", "desk-egress"):
        assert on.env(service)["FRONTDESK_PEERS"] == "peers" and off.env(service)["FRONTDESK_PEERS"] == "", service


# ── the order on a server: the installer, stack-init, up ──

def _installer(tmp_path, monkeypatch, modules: str):
    """scripts/installer.py over a server's settings, with what it runs recorded: stack-init's federation part is the
    real one, and each `scripts/stack up` notes whether federation's two bearers were there."""
    spec = importlib.util.spec_from_file_location("installer_wiring", os.path.join(ROOT, "scripts", "installer.py"))
    ins = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ins)
    init, data, ran = _stack_init(), tmp_path / "data", []
    init.make_desk_dirs(str(data), os.getuid(), os.getgid())                 # circles already runs here
    env = tmp_path / "instance.env"
    env.write_text(f"STACK_LAYOUT=hardened\nMODULES={modules}\nDATA_DIR={data}\nSTATE_DIR={tmp_path}\n")
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(env))

    def run(cmd, **kw):
        name, on = os.path.basename(cmd[1] if cmd[0] == sys.executable else cmd[0]), ins.settings_now()["MODULES"].split(",")
        if name == "stack-init.py" and "federation" in on:
            init.make_federation_dirs(str(data), os.getuid(), os.getgid())
        keys = data / "circles" / "keys"
        held = all((keys / b / "bearer").is_file() and (keys / b / "bearer").stat().st_size >= 32
                   for b in init.FEDERATION_BEARERS)
        ran.append((name, [a for a in cmd[1:] if not a.startswith("/")], held, "federation" in on))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(ins, "run", run)
    for quiet in ("take_ownership", "fetch_images", "module_setup", "module_questions"):
        monkeypatch.setattr(ins, quiet, lambda *a, **k: None)
    monkeypatch.setattr(ins, "wait_healthy", lambda *a, **k: [])
    monkeypatch.setattr(ins, "secret_names", lambda *a, **k: set())
    return ins, ran


def test_module_add_writes_federation_s_bearers_before_up_where_circles_already_runs(tmp_path, monkeypatch):
    ins, ran = _installer(tmp_path, monkeypatch, "suslik,circles")
    assert ins.cmd_module(["add", "federation"]) == 0
    ups = [i for i, (name, args, _, _) in enumerate(ran) if name == "stack" and args[:1] == ["up"]]
    inits = [i for i, r in enumerate(ran) if r[0] == "stack-init.py"]
    assert ups and inits and inits[0] < ups[0]
    assert all(ran[i][2] and ran[i][3] for i in ups), ran                    # both bearers, and the module on
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    assert '\n    if "federation" in modules:\n        make_federation_dirs(' in src[src.index("def main("):]


def test_module_add_stops_before_up_when_stack_init_fails(tmp_path, monkeypatch):
    ins, ran = _installer(tmp_path, monkeypatch, "suslik,circles")
    real = ins.run

    def run(cmd, **kw):
        if any(a.endswith("stack-init.py") for a in cmd):
            raise ins.Stop("stack-init failed")
        return real(cmd, **kw)
    monkeypatch.setattr(ins, "run", run)
    with pytest.raises(ins.Stop):
        ins.cmd_module(["add", "federation"])
    assert not [r for r in ran if r[0] == "stack" and r[1][:1] == ["up"]]


def test_module_remove_recreates_the_two_services_that_held_federation_s_part(tmp_path, monkeypatch):
    ins, ran = _installer(tmp_path, monkeypatch, "suslik,circles,federation")
    assert ins.cmd_module(["remove", "federation"]) == 0
    (up,) = [r for r in ran if r[0] == "stack" and r[1][:1] == ["up"]]
    assert up[1][-2:] == ["desk-core", "desk-egress"] and up[3] is False     # with the module already off


def test_circles_is_never_removed_from_under_federation(tmp_path, monkeypatch):
    ins, ran = _installer(tmp_path, monkeypatch, "suslik,circles,federation")
    with pytest.raises(ins.Stop, match="needed by: federation"):
        ins.cmd_module(["remove", "circles"])
    assert ran == []


def test_federation_without_circles_is_refused_and_says_what_to_run(tmp_path):
    init = _stack_init()
    get = {"DATA_DIR": str(tmp_path)}.get
    refused, made = init.front_desk(get, {"suslik", "federation"}, docker_version=lambda: pytest.fail("asked Docker"))
    assert made == [] and len(refused) == 1 and "./install module add federation" in refused[0]
    assert not list(tmp_path.iterdir())
