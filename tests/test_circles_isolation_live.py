# SPDX-License-Identifier: AGPL-3.0-only
"""The front desk's isolation against a real Docker daemon (the circles design §16.2, "Live isolation"): the networks,
addresses and egress of stack/compose.yml's front-desk services, with stand-ins for what they run, must stop every
path the design says is closed, and leave open the few it needs.

The project is built from stack/compose.yml itself: each front-desk service, Memgraph, graph-tools, the embedder and
the gateway keep their real `networks` (names, addresses, `internal`), so a change there changes what is tested.
What runs inside is a stand-in (a listener on the service's real port, from the front desk's own pinned base image),
except desk-egress, which runs the real proxy with its real command, and desk-edge, which runs the edge's real image
(stack/public-edge, built from this checkout) and asker-edge.Caddyfile of the experimental overlay.

    CIRCLES_LIVE=1 python -m pytest -m docker tests/test_circles_isolation_live.py

Needs a Docker daemon on this machine (bind mounts of this checkout), Compose v2, and the internet for the egress
checks. It brings up its own project (`circles-iso-<random>`, on STACK_NET 10.213.250 unless CIRCLES_LIVE_NET says
otherwise), caps every container, and takes it all down again, the edge image it built included. On the CI server
(test.yml's isolation job) CIRCLES_LIVE_PROJECT and CIRCLES_LIVE_EDGE_IMAGE name the project and that image after the
run, CIRCLES_LIVE_CGROUP_PARENT puts every container in the runners' capped slice, and each container and the image
carry the run's suslik.ci label for the box's janitor (scripts/ci-janitor.sh). Skipped otherwise, and by default (pytest.ini excludes
the `docker` marker). desk-llm-proxy's own refusals (bearer, signatures, prompts) and the gateway's owner routes are
desk-core's side and tested there."""
import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

import pytest

pytestmark = pytest.mark.docker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

if os.environ.get("CIRCLES_LIVE") != "1" or not shutil.which("docker"):
    pytest.skip("needs CIRCLES_LIVE=1 and a Docker daemon on this machine (see the module docstring)",
                allow_module_level=True)

import yaml  # noqa: E402


class _ComposeLoader(yaml.SafeLoader):
    """Compose's merge tags (`!override`, `!reset`) read as their plain value (as tests/test_stack.py reads them)."""


for _tag in ("!override", "!reset"):
    _ComposeLoader.add_constructor(_tag, lambda loader, node: (
        loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
        else loader.construct_mapping(node) if isinstance(node, yaml.MappingNode) else loader.construct_scalar(node)))

NET = os.environ.get("CIRCLES_LIVE_NET", "10.213.250")
EDGE_IMAGE = os.environ.get("CIRCLES_LIVE_EDGE_IMAGE") or "circles-iso/public-edge:test"
FRONT_IMAGE = os.environ.get("CIRCLES_LIVE_FRONT_IMAGE") or "circles-iso/frontdesk:test"
CGROUP_PARENT = os.environ.get("CIRCLES_LIVE_CGROUP_PARENT", "")
# what the CI server's janitor removes when a killed job could not (scripts/ci-janitor.sh)
CI_LABEL = {"suslik.ci": os.environ["GITHUB_RUN_ID"]} if os.environ.get("GITHUB_RUN_ID") else {}
# the front desk's own base image (frontdesk/Dockerfile), and the edge's Caddy (the experimental overlay)
BASE = re.search(r"^FROM (\S+)", open(os.path.join(ROOT, "frontdesk", "Dockerfile")).read(), re.M).group(1)
FRONT = ("desk-gate", "desk-core", "desk-llm", "desk-llm-proxy")
TARGETS = ("memgraph", "graph-tools", "embedder", "suslik-gateway")
PUSH = "fcm.googleapis.com"
PROVIDER = "api.anthropic.com"
# a stand-in listener on each port, answering any request with what a hostile service would send
LISTEN = r"""
import http.server, socketserver, sys, threading
class H(http.server.BaseHTTPRequestHandler):
    def _go(self):
        body = b"<script>document.title='pwned'</script>"
        # desk-gate's own routes answer a caller without a session 404 (frontdesk/gate.py); anything else, 200
        self.send_response(404 if self.path in ("/v1/approvers", "/v1/session", "/v1/asks") else 200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Service-Worker-Allowed", "/")
        self.send_header("Server", "stand-in")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    do_GET = do_POST = _go
    def log_message(self, *a): pass
class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
for a in sys.argv[1:]:
    host, _, port = a.rpartition(":")
    threading.Thread(target=S((host or "0.0.0.0", int(port)), H).serve_forever).start()
"""
# where each stand-in listens: the front desk's services exactly where compose tells them to (their *_LISTEN
# settings), the others on every address
PORTS = {"memgraph": [":7687"], "graph-tools": [":8765"], "embedder": [":8000"], "suslik-gateway": [":8080"]}


def listens(svc: dict) -> list[str]:
    env = svc.get("environment") or {}
    return [re.sub(r"\$\{STACK_NET:-[0-9.]+\}", NET, v) for k, v in sorted(env.items()) if "_LISTEN" in k]
# a TCP connect, a CONNECT through a proxy, or a name lookup, from inside a container: prints ok or fail: why
PROBE = r"""
import base64, socket, sys
kind, *a = sys.argv[1:]
try:
    if kind == "tcp":
        socket.create_connection((a[0], int(a[1])), timeout=4).close()
        print("ok")
    elif kind == "dns":
        print("ok " + socket.getaddrinfo(a[0], 443)[0][4][0])
    elif kind == "connect":
        proxy, target, who = a[0], a[1], a[2] if len(a) > 2 else ""
        h, p = proxy.rsplit(":", 1)
        s = socket.create_connection((h, int(p)), timeout=8)
        auth = ("Proxy-Authorization: Basic " + base64.b64encode(who.encode()).decode() + "\r\n") if who else ""
        s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{auth}\r\n".encode())
        s.settimeout(20)
        line = s.recv(256).split(b"\r\n")[0].decode(errors="replace")
        print("ok " + line if " 200 " in line + " " else "fail " + line)
except Exception as e:
    print(f"fail {type(e).__name__}: {e}")
"""


def sh(*cmd, check=True, timeout=300, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    if check and r.returncode:
        raise AssertionError(f"{' '.join(cmd)}: {r.returncode}\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")
    return r


def project(tmp: str, bearers: dict[str, str]) -> dict:
    """The test's compose project: the real networks and attachments, stand-ins inside, every container capped."""
    real = yaml.safe_load(open(os.path.join(ROOT, "stack", "compose.yml")))
    with open(os.path.join(ROOT, "stack", "optional", "suslik", "EXPERIMENTAL_OF_DATA_DIR.yml")) as f:
        overlay = yaml.load(f, Loader=_ComposeLoader)
    services, used = {}, set()
    cap = {"mem_limit": "96m", "memswap_limit": "96m", "cpus": 0.25, "pids_limit": 64, "cap_drop": ["ALL"],
           "security_opt": ["no-new-privileges:true"], "read_only": True, "tmpfs": ["/tmp:size=4m"],
           "user": "65534:65534", "labels": {"suslik.test": "circles-isolation", **CI_LABEL}}
    if CGROUP_PARENT:
        cap["cgroup_parent"] = CGROUP_PARENT
    for name in FRONT + TARGETS:
        svc = real["services"][name]
        nets = svc["networks"]
        used |= set(nets)
        services[name] = {**cap, "image": BASE, "networks": nets,
                          "volumes": [f"{tmp}/listen.py:/t/listen.py:ro", f"{tmp}/probe.py:/t/probe.py:ro"],
                          "entrypoint": ["python3", "/t/listen.py", *(PORTS.get(name) or listens(svc))]}
    eg = real["services"]["desk-egress"]
    used |= set(eg["networks"])
    services["desk-egress"] = {**cap, "image": BASE, "networks": eg["networks"], "command": eg["command"],
                               "working_dir": eg["working_dir"], "environment": eg["environment"],
                               "volumes": [v.replace("${DATA_DIR}", tmp) for v in eg["volumes"]]
                               + [f"{tmp}/probe.py:/t/probe.py:ro"],
                               "mem_limit": "128m", "memswap_limit": "128m", "pids_limit": 128}
    edge = overlay["services"]["desk-edge"]
    used |= set(edge["networks"])
    # the edge's own image (stack/public-edge: Caddy with the rate limit), built here from the checkout
    services["desk-edge"] = {**cap, "build": {"context": edge["build"]["context"], "labels": {**CI_LABEL}},
                             "image": EDGE_IMAGE, "networks": edge["networks"],
                             "environment": edge["environment"], "volumes": edge["volumes"],
                             "ports": ["127.0.0.1::8080"], "mem_limit": "64m", "memswap_limit": "64m"}
    # a browser on the internet side of the edge
    services["client"] = {**cap, "image": BASE, "networks": ["public"], "entrypoint": ["sleep", "3600"],
                          "volumes": [f"{tmp}/probe.py:/t/probe.py:ro"]}
    used.add("public")
    return {"services": services, "networks": {n: real["networks"][n] for n in sorted(used)}}


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    tmp = str(tmp_path_factory.mktemp("circles-iso"))
    os.chmod(tmp, 0o755)
    for name, text in (("listen.py", LISTEN), ("probe.py", PROBE)):
        with open(os.path.join(tmp, name), "w") as f:
            f.write(text)
        os.chmod(os.path.join(tmp, name), 0o644)
    bearers = {}
    for client in ("desk-gate", "desk-llm-proxy"):
        d = os.path.join(tmp, "circles", "keys", f"{client}-desk-egress")
        os.makedirs(d, mode=0o755)
        bearers[client] = secrets.token_hex(32)
        with open(os.path.join(d, "bearer"), "w") as f:
            f.write(bearers[client])
        os.chmod(os.path.join(d, "bearer"), 0o644)
    name = os.environ.get("CIRCLES_LIVE_PROJECT") or f"circles-iso-{secrets.token_hex(3)}"
    path = os.path.join(tmp, "compose.yml")
    with open(path, "w") as f:
        yaml.safe_dump(project(tmp, bearers), f)
    env = {**os.environ, "STACK_NET": NET, "DESK_PUSH_HOSTS": PUSH,
           "PUID": "65534", "PGID": "65534", "CX_EGRESS_REFUSE": ""}
    base = ["docker", "compose", "-p", name, "--project-directory", ROOT, "-f", path]
    try:
        sh(*base, "up", "-d", "--build", "--quiet-pull", env=env, timeout=900)
        ids = {s: sh(*base, "ps", "-q", s, env=env).stdout.strip() for s in (*FRONT, *TARGETS, "desk-egress",
                                                                            "desk-edge", "client")}
        port = sh(*base, "port", "desk-edge", "8080", env=env).stdout.strip().rsplit(":", 1)[1]
        addr = {}
        for s, cid in ids.items():
            nets = json.loads(sh("docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", cid).stdout)
            addr[s] = {n.removeprefix(f"{name}_"): v["IPAddress"] for n, v in nets.items()}
        deadline = time.time() + 60
        while time.time() < deadline:
            if "ok" in probe(ids["desk-gate"], "tcp", f"{NET}.236", "3128"):
                break
            time.sleep(1)
        gateways = {}
        for net in project_nets(path):
            cfg = json.loads(sh("docker", "network", "inspect", "-f", "{{json .IPAM.Config}}", f"{name}_{net}").stdout)
            gateways[net] = [c["Gateway"] for c in cfg if c.get("Gateway")]
        yield {"ids": ids, "addr": addr, "port": port, "bearers": bearers, "base": base, "env": env,
               "gateways": gateways}
    finally:
        logs = sh(*base, "logs", "--no-color", env=env, check=False).stdout
        sh(*base, "down", "-v", "--remove-orphans", "-t", "2", env=env, check=False, timeout=300)
        sh("docker", "image", "rm", EDGE_IMAGE, check=False, timeout=120)
        assert not any(b in logs for b in bearers.values()), "a bearer reached a container log"


def project_nets(path: str) -> list[str]:
    return sorted(yaml.safe_load(open(path))["networks"])


def probe(cid: str, *args: str) -> str:
    return sh("docker", "exec", cid, "python3", "/t/probe.py", *args, check=False, timeout=60).stdout.strip()


def basic(who: str, bearer: str) -> str:
    return f"{who}:{bearer}"


def every_address(stack, service: str) -> list[str]:
    return sorted(set(stack["addr"][service].values()))


# ── what is in the front desk's own image ──
# every zone and every old name in the tz data's own source, read by the one function the front desk reads zones with;
# then the day signer over a circles directory whose home zone has an old name
IN_IMAGE = r"""
import glob, importlib.util, json, os, sys
sys.path.insert(0, "/app")
import daysign, proto
src = [os.path.join(d, "tzdata.zi") for d in ("/usr/share/zoneinfo", os.path.join(os.path.dirname(
    importlib.util.find_spec("tzdata").origin), "zoneinfo"))]
names = set()
for path in filter(os.path.exists, src):
    for line in open(path, encoding="utf-8"):
        f = line.split()
        if f and f[0] in ("Z", "L"):
            names.add(f[1] if f[0] == "Z" else f[2])
got = daysign.run("/circles", int(sys.argv[1]), state_dir="/circles/again")
(manifest,) = glob.glob("/circles/days/*/manifest.json")
print(json.dumps({"names": len(names), "unknown": sorted(n for n in names if proto.zone(n) is None),
                  "people": got["people"], "from": json.load(open(manifest, encoding="utf-8"))["obj"]["from"]}))
"""


def test_the_front_desks_image_knows_every_time_zone_a_browser_may_name(tmp_path):
    """Browsers still send the names IANA has replaced (Asia/Calcutta), and a home zone may be saved under one. The
    base image leaves them out, so only the built image can show that they are there."""
    from frontdesk_core_kit import NOW, Kit
    kit = Kit(tmp_path)
    kit.home_zone = "Asia/Calcutta"
    kit.setup_person()
    kit.clock.t = NOW + 12 * 3600_000                         # the 15th in UTC, the 16th there
    kit.days(kit.person, "2027-01-20", 3)
    shutil.rmtree(os.path.join(kit.dir, "days", kit.person))  # what the image's own run must write
    labels = [x for k, v in CI_LABEL.items() for x in ("--label", f"{k}={v}")]
    try:
        sh("docker", "build", "-q", *labels, "-t", FRONT_IMAGE, os.path.join(ROOT, "frontdesk"), timeout=600)
        r = sh("docker", "run", "--rm", *labels, *(["--cgroup-parent", CGROUP_PARENT] if CGROUP_PARENT else []),
               "--network", "none", "--read-only", "--cap-drop", "ALL", "--memory", "512m", "--pids-limit", "64",
               "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{kit.dir}:/circles", FRONT_IMAGE, "-c", IN_IMAGE,
               str(kit.clock.t), timeout=120)
    finally:
        sh("docker", "image", "rm", FRONT_IMAGE, check=False, timeout=120)
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["names"] > 500 and out["unknown"] == []
    assert out["people"] == 1 and out["from"] == "2027-01-16", out


# ── from desk-llm, nothing but desk-llm-proxy (and desk-egress refuses it: it holds no bearer) ──
def test_desk_llm_reaches_its_proxy_and_nothing_else(stack):
    llm = stack["ids"]["desk-llm"]
    assert probe(llm, "tcp", f"{NET}.252", "8794") == "ok"               # the proxy: the one path it has
    # desk-core is on desk-llm to call desk-llm, and listens only on its other networks
    for target, port in (("memgraph", "7687"), ("graph-tools", "8765"), ("embedder", "8000"),
                         ("suslik-gateway", "8080"), ("desk-core", "8791"), ("desk-core", "8792"),
                         ("desk-gate", "8790")):
        for ip in [target, *every_address(stack, target)]:
            assert probe(llm, "tcp", ip, port).startswith("fail"), (target, ip, port)
    for ip, port in (("1.1.1.1", "443"), ("169.254.169.254", "80"), (f"{NET}.1", "22")):
        assert probe(llm, "tcp", ip, port).startswith("fail"), (ip, port)
    # desk-egress sits on desk-llm for the proxy; without a bearer it takes nobody anywhere
    assert probe(llm, "connect", f"{NET}.253:3128", f"{PROVIDER}:443").startswith("fail")
    stolen = basic("desk-gate", "0" * 64)
    assert probe(llm, "connect", f"{NET}.253:3128", f"{PROVIDER}:443", stolen).startswith("fail")


# ── desk-gate and desk-core: no graph, no internet, no gateway beyond their own ──
def test_desk_gate_and_desk_core_reach_no_graph_and_no_internet(stack):
    for name in ("desk-gate", "desk-core"):
        cid = stack["ids"][name]
        for target, port in (("memgraph", "7687"), ("graph-tools", "8765"), ("embedder", "8000")):
            for ip in [target, *every_address(stack, target)]:
                assert probe(cid, "tcp", ip, port).startswith("fail"), (name, target, ip)
        for ip, port in (("1.1.1.1", "443"), ("8.8.8.8", "53"), ("169.254.169.254", "80")):
            assert probe(cid, "tcp", ip, port).startswith("fail"), (name, ip, port)
    gate = stack["ids"]["desk-gate"]
    assert probe(gate, "tcp", f"{NET}.243", "8792") == "ok"             # desk-gate's one way to desk-core
    assert probe(gate, "tcp", f"{NET}.227", "8791").startswith("fail")  # not desk-core's owner side
    assert probe(gate, "tcp", "suslik-gateway", "8080").startswith("fail")
    assert probe(gate, "tcp", f"{NET}.226", "8080").startswith("fail")
    core = stack["ids"]["desk-core"]
    assert probe(core, "tcp", f"{NET}.226", "8080") == "ok"             # the gateway on `desk`: its owner routes
    assert probe(core, "tcp", f"{NET}.162", "8080").startswith("fail")  # not the gateway's `suslik` side
    assert probe(core, "tcp", f"{NET}.236", "3128").startswith("fail")  # not desk-gate's side of desk-egress
    # desk-core shares desk-llm with desk-egress, and holds no bearer: desk-egress takes it nowhere
    for target in (f"{PROVIDER}:443", f"{PUSH}:443", "example.com:443"):
        assert probe(core, "connect", f"{NET}.253:3128", target).startswith("fail"), target
        assert probe(core, "connect", f"{NET}.253:3128", target, basic("desk-core", "0" * 64)).startswith("fail")


# ── the host itself: no front-desk container reaches a service of this machine through its networks' gateways ──
def test_no_front_desk_container_reaches_the_host_through_a_gateway(stack):
    real = yaml.safe_load(open(os.path.join(ROOT, "stack", "compose.yml")))
    for name in FRONT:
        for net in real["services"][name]["networks"]:
            for gw in stack["gateways"].get(net, []):
                for port in ("22", "2375", "80", "443"):
                    assert probe(stack["ids"][name], "tcp", gw, port).startswith("fail"), (name, net, gw, port)


# ── desk-egress: each client to its own hosts only ──
def test_desk_egress_takes_desk_gate_only_to_the_push_hosts(stack):
    gate, b = stack["ids"]["desk-gate"], stack["bearers"]
    me = basic("desk-gate", b["desk-gate"])
    assert probe(gate, "connect", f"{NET}.236:3128", f"{PUSH}:443", me).startswith("ok")
    for target in (f"{PROVIDER}:443", "example.com:443", f"{PUSH}:80", f"{NET}.243:8792", "10.0.0.1:443",
                   "169.254.169.254:80", "127.0.0.1:3128"):
        assert probe(gate, "connect", f"{NET}.236:3128", target, me).startswith("fail"), target
    # the other client's bearer does not work from here, nor does no bearer
    assert probe(gate, "connect", f"{NET}.236:3128", f"{PUSH}:443",
                 basic("desk-llm-proxy", b["desk-llm-proxy"])).startswith("fail")
    assert probe(gate, "connect", f"{NET}.236:3128", f"{PUSH}:443").startswith("fail")


def test_desk_egress_takes_desk_llm_proxy_only_to_the_provider(stack):
    proxy, b = stack["ids"]["desk-llm-proxy"], stack["bearers"]
    me = basic("desk-llm-proxy", b["desk-llm-proxy"])
    assert probe(proxy, "connect", f"{NET}.253:3128", f"{PROVIDER}:443", me).startswith("ok")
    for target in (f"{PUSH}:443", "example.com:443", f"{NET}.251:8793", "192.168.0.1:443", "[::1]:443"):
        assert probe(proxy, "connect", f"{NET}.253:3128", target, me).startswith("fail"), target
    for ip, port in (("1.1.1.1", "443"), ("memgraph", "7687"), (f"{NET}.243", "8792")):
        assert probe(proxy, "tcp", ip, port).startswith("fail"), (ip, port)


# ── DNS: no front-desk container resolves an outside name (CVE-2024-29018 and internal networks) ──
def test_no_front_desk_container_resolves_an_outside_name(stack):
    version = sh("docker", "version", "--format", "{{.Server.Version}}").stdout.strip()
    for name in FRONT:
        for host in ("example.com", PROVIDER, PUSH):
            got = probe(stack["ids"][name], "dns", host)
            assert got.startswith("fail"), (name, host, got, version)
    # desk-egress is the one exit: it resolves (a control that the lookups above could succeed at all)
    assert probe(stack["ids"]["desk-egress"], "dns", PROVIDER).startswith("ok")


# ── the asker host: /v1/* always carries the forced headers, whatever desk-gate sends ──
def fetch(url: str) -> tuple[int, object]:
    """(status, headers) of a GET, an error status included (urlopen raises on one)."""
    try:
        r = urllib.request.urlopen(urllib.request.Request(url), timeout=10)
        return r.status, r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.headers


def test_the_edge_forces_its_headers_on_v1_whatever_desk_gate_sends(stack):
    """The stand-in desk-gate answers HTML with a hostile Server and Service-Worker-Allowed: 404 on desk-gate's own
    routes, as desk-gate answers a caller without a session, and 200 elsewhere. The edge's headers hold on both."""
    url = f"http://127.0.0.1:{stack['port']}"
    for path, status in (("/v1/approvers", 404), ("/v1/session", 404), ("/v1/asks", 404), ("/v1/elsewhere", 200)):
        code, h = fetch(url + path)
        assert code == status, (path, code)
        forced = {k: h[k] for k in ("Content-Type", "X-Content-Type-Options", "Content-Security-Policy",
                                    "Cache-Control")}
        assert forced == {"Content-Type": "application/json", "X-Content-Type-Options": "nosniff",
                          "Content-Security-Policy": "sandbox; default-src 'none'", "Cache-Control": "no-store"}, path
        assert "Service-Worker-Allowed" not in h and "Server" not in h, (path, dict(h))
    page = urllib.request.urlopen(url + "/", timeout=10)
    assert "script-src 'self'" in page.headers["Content-Security-Policy"]
    # desk-gate gone, the edge still up: a JSON 503, never desk-gate's words
    sh("docker", "stop", "-t", "1", stack["ids"]["desk-gate"])
    try:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(url + "/v1/approvers", timeout=15)
        assert e.value.code == 503 and json.loads(e.value.read()) == {"error": "down"}
        assert e.value.headers["Content-Type"].startswith("application/json")
    finally:
        sh("docker", "start", stack["ids"]["desk-gate"])
