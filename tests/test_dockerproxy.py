# SPDX-License-Identifier: AGPL-3.0-only
"""The scheduler's docker-socket proxy: what it lets through and what it refuses
(stack/dockerproxy/proxy.py, docs/SECURITY.md)."""
import importlib.util
import json
import os
import socket
import socketserver
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("dockerproxy", os.path.join(ROOT, "stack/dockerproxy/proxy.py"))
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)

P = proxy.Policy("bot", ["/opt/bot", "/srv/vault", "/srv/data"], realpath=lambda p: p)
OWN = {"com.docker.compose.project": "bot"}
LABELS = {("containers", "mine"): OWN, ("containers", "theirs"): {"com.docker.compose.project": "other"},
          ("networks", "bot_graph"): OWN, ("networks", "bridge"): {}}
labels = lambda kind, ident: LABELS.get((kind, ident))                    # noqa: E731


def create(**host):
    hc = {"SecurityOpt": ["no-new-privileges:true"], "NetworkMode": "bot_graph",
          "Binds": ["/opt/bot/config:/opt/mybot/config:ro", "bot_graphiti_feeder_state:/data"]}
    hc.update(host)
    return {"Image": "x", "Labels": dict(OWN), "HostConfig": hc}


def decide(method, path, body=None, query=None):
    return P.decide(method, path, query or {}, body, labels)


def test_a_compose_run_of_this_project_is_allowed():
    assert decide("POST", "/containers/create", create()) == ""
    assert decide("POST", "/containers/create", create(
        Mounts=[{"Type": "bind", "Source": "/srv/vault/Telegram", "Target": "/telegram"},
                {"Type": "volume", "Source": "bot_state", "Target": "/state"},
                {"Type": "tmpfs", "Target": "/tmp"}], CapAdd=["NET_BIND_SERVICE"])) == ""
    for verb in ("start", "stop", "kill", "restart", "wait", "attach", "resize", "rename", "exec"):
        assert decide("POST", f"/containers/mine/{verb}", {}) == "", verb
    assert decide("DELETE", "/containers/mine") == ""
    assert decide("POST", "/exec/abc/start", {"Detach": False}) == ""
    assert decide("POST", "/images/create", None, {"fromImage": "memgraph/memgraph", "tag": "3"}) == ""
    assert decide("POST", "/networks/bot_graph/connect", {"Container": "mine"}) == ""
    assert decide("POST", "/volumes/create", {"Name": "bot_x", "Labels": dict(OWN)}) == ""
    for path in ("/_ping", "/version", "/containers/json", "/containers/theirs/json", "/images/x/json",
                 "/containers/mine/logs", "/events"):
        assert decide("GET", path) == "", path


@pytest.mark.parametrize("host", [
    {"Privileged": True},
    {"PidMode": "host"}, {"IpcMode": "host"}, {"UTSMode": "host"}, {"UsernsMode": "host"},
    {"NetworkMode": "host"}, {"NetworkMode": "container:abc"}, {"NetworkMode": "bridge"},
    {"NetworkMode": "other_graph"},
    {"CapAdd": ["SYS_ADMIN"]}, {"CapAdd": ["NET_BIND_SERVICE", "SYS_PTRACE"]},
    {"Devices": [{"PathOnHost": "/dev/sda"}]}, {"DeviceRequests": [{"Count": -1}]},
    {"VolumesFrom": ["theirs"]}, {"Sysctls": {"kernel.x": "1"}}, {"Runtime": "sysbox"},
    {"SecurityOpt": []}, {"SecurityOpt": ["no-new-privileges:true", "seccomp=unconfined"]},
    {"SecurityOpt": ["no-new-privileges:true", "apparmor=unconfined"]},
    {"SecurityOpt": ["no-new-privileges:false"]},
    {"Binds": ["/:/host"]}, {"Binds": ["/etc:/x:ro"]}, {"Binds": ["/var/run/docker.sock:/var/run/docker.sock"]},
    {"Binds": ["/opt/bot/../../etc:/x"]}, {"Binds": ["/opt/botx/a:/x"]}, {"Binds": ["other_graphiti_feeder_state:/data"]},
    {"Binds": ["/srv/data/docker.sock:/s"]},
    {"Mounts": [{"Type": "bind", "Source": "/root", "Target": "/x"}]},
    {"Mounts": [{"Type": "volume", "Source": "other_vol", "Target": "/x"}]},
    {"Mounts": [{"Type": "npipe", "Source": "x", "Target": "/x"}]},
    {"Mounts": [{"Type": "volume", "Source": "bot_v", "Target": "/x",
                 "VolumeOptions": {"DriverConfig": {"Options": {"device": "/"}}}}]},
])
def test_create_refuses_every_way_out(host):
    assert decide("POST", "/containers/create", create(**host)) != ""


# ── the host's front-door network (SUSLIK_AUTH_NETWORK) ──────────────────────────────────────────────────────
FD = proxy.Policy("bot", ["/opt/bot"], realpath=lambda p: p, front_door="door")


def _on_door(service, net="door", mode="bot_graph", **labels_):
    body = create(NetworkMode=mode, Binds=[])
    body["Labels"] = {**OWN, "com.docker.compose.service": service, **labels_}
    body["NetworkingConfig"] = {"EndpointsConfig": {"bot_graph": {}, net: {}}}
    return body


def test_a_front_door_service_can_be_made_again_on_its_network():
    """Allowing a Drive in the app makes the assistant's container again; refused, it kept its old settings."""
    make = lambda b, p=FD: p.decide("POST", "/containers/create", {}, b, labels)                    # noqa: E731
    for service in ("openclaw-gateway", "suslik-gateway", "graph-ui", "media-proxy"):
        assert make(_on_door(service)) == "" and make(_on_door(service, mode="door")) == ""
    assert make(_on_door("openclaw-gateway", net="other")) == "network outside this project"
    assert make(_on_door("openclaw-gateway"), P) == "network outside this project"  # not configured
    assert make(_on_door("openclaw-gateway", **{proxy.EXTENSION_LABEL: "x"})) == "network outside this project"
    assert make(_on_door("openclaw-gateway", **{proxy.SANDBOX_LABEL: "x"})) == "network outside this project"
    body = _on_door("openclaw-gateway")
    body["Labels"]["com.docker.compose.project"] = "other"
    assert make(body)


def test_a_front_door_service_can_join_its_network_later():
    known = {("containers", "gw"): {**OWN, "com.docker.compose.service": "openclaw-gateway"},
             ("containers", "run"): {**OWN, proxy.SANDBOX_LABEL: "x"},
             ("containers", "theirs"): {"com.docker.compose.service": "openclaw-gateway"}, ("networks", "door"): {}}
    join = lambda c, p=FD: p.decide("POST", "/networks/door/connect", {}, {"Container": c}, lambda k, i: known.get((k, i)))  # noqa: E731
    assert join("gw") == ""
    assert join("run") and join("theirs") and join("nobody") and join("gw", P)


def test_a_container_may_share_the_network_of_this_projects_own_only():
    """browser-helper sits on the gateway's network and is made again after the gateway is."""
    known = {("containers", "gw"): OWN, ("containers", "theirs"): {"com.docker.compose.project": "other"},
             ("containers", "box"): {**OWN, proxy.SANDBOX_LABEL: "x"}, ("containers", "ext"): {**OWN, proxy.EXTENSION_LABEL: "x"}}

    def make(target, **more):
        body = create(NetworkMode=f"container:{target}", Binds=[])
        body["Labels"].update(more)
        return P.decide("POST", "/containers/create", {}, body, lambda k, i: known.get((k, i)))
    assert make("gw") == ""
    for target in ("theirs", "box", "ext", "gone"):
        assert make(target) == "NetworkMode=container", target
    assert make("gw", **{proxy.SANDBOX_LABEL: "x"}) and make("gw", **{proxy.EXTENSION_LABEL: "x"})
    assert P.decide("POST", "/containers/create", {}, create(PidMode="container:gw"), lambda k, i: known.get((k, i)))


def test_create_needs_this_projects_label_and_networks():
    body = create()
    body["Labels"] = {"com.docker.compose.project": "other"}
    assert decide("POST", "/containers/create", body)
    body = create()
    del body["Labels"]
    assert decide("POST", "/containers/create", body)
    assert decide("POST", "/containers/create", None)
    body = create()
    body["NetworkingConfig"] = {"EndpointsConfig": {"auth-gateway_default": {}}}
    assert decide("POST", "/containers/create", body)


NP = proxy.Policy("bot", ["/opt/bot"], realpath=lambda p: p, subnets=["10.213.7.0/24"])


def network(**over):
    """What compose sends to create stack/compose.yml's `edge` network (and, with Options, `egress`)."""
    body = {"Name": "bot_edge", "Driver": "bridge", "Internal": True, "Attachable": False, "EnableIPv6": False,
            "Labels": {**OWN, "com.docker.compose.network": "edge", "com.docker.compose.version": "5.6.0"},
            "IPAM": {"Driver": "default", "Config": [{"Subnet": "10.213.7.32/28"}]}}
    body.update(over)
    return body


def test_this_projects_networks_may_be_created_inside_the_stacks_subnet():
    assert NP.decide("POST", "/networks/create", {}, network(), labels) == ""
    assert NP.decide("POST", "/networks/create", {}, network(
        Name="bot_egress", Internal=False, Options={"com.docker.network.bridge.enable_icc": "false"},
        IPAM={"Config": [{"Subnet": "10.213.7.64/27"}]}), labels) == ""
    assert NP.decide("POST", "/networks/create", {}, network(
        IPAM={"Config": [{"Subnet": "10.213.7.0/29", "Gateway": "10.213.7.1", "IPRange": "10.213.7.4/30"}]}), labels) == ""


@pytest.mark.parametrize("over", [
    {"Labels": {"com.docker.compose.project": "other"}}, {"Labels": None}, {"Name": "other_edge"}, {"Name": "edge"},
    {"Driver": "macvlan"}, {"Driver": "host"}, {"Driver": "overlay"}, {"Scope": "swarm"}, {"Ingress": True},
    {"ConfigOnly": True}, {"ConfigFrom": {"Network": "bot_cfg"}}, {"EnableIPv6": True},
    {"Options": {"parent": "eth0"}}, {"Options": {"com.docker.network.bridge.name": "eth0"}},
    {"IPAM": {"Driver": "dhcp", "Config": [{"Subnet": "10.213.7.32/28"}]}},
    {"IPAM": {"Config": [{"Subnet": "10.213.7.32/28"}], "Options": {"x": "y"}}},
    {"IPAM": {"Config": []}}, {"IPAM": None},
    {"IPAM": {"Config": [{"Subnet": "192.168.1.0/24"}]}}, {"IPAM": {"Config": [{"Subnet": "10.213.0.0/16"}]}},
    {"IPAM": {"Config": [{"Subnet": "10.213.7.32/28", "Gateway": "192.168.1.1"}]}},
    {"IPAM": {"Config": [{"Subnet": "10.213.7.32/28", "IPRange": "10.0.0.0/8"}]}},
    {"IPAM": {"Config": [{"Subnet": "10.213.7.32/28", "AuxiliaryAddresses": {"h": "10.213.7.33"}}]}},
    {"IPAM": {"Config": [{"Subnet": "not-a-net"}]}},
])
def test_a_network_that_is_not_a_plain_bridge_of_this_project_in_its_subnet_is_refused(over):
    assert NP.decide("POST", "/networks/create", {}, network(**over), labels) != ""


def test_without_subnets_no_network_is_created():
    assert P.decide("POST", "/networks/create", {}, network(), labels) != ""


def test_a_symlink_out_of_the_roots_is_refused():
    p = proxy.Policy("bot", ["/srv/data"], realpath=lambda path: "/" if path == "/srv/data/link" else path)
    assert p.bind_ok("/srv/data/ok") and not p.bind_ok("/srv/data/link")


@pytest.mark.parametrize("method,path,body,query", [
    ("POST", "/containers/theirs/start", None, None), ("POST", "/containers/theirs/exec", {}, None),
    ("POST", "/containers/unknown/stop", None, None), ("DELETE", "/containers/theirs", None, None),
    ("POST", "/containers/mine/exec", {"Privileged": True}, None),
    ("POST", "/containers/mine/update", {}, None), ("POST", "/containers/mine/pause", None, None),
    ("POST", "/containers/prune", None, None), ("POST", "/build", None, None),
    ("POST", "/images/create", None, {"fromSrc": "http://x/rootfs.tar"}), ("POST", "/images/load", None, None),
    ("POST", "/networks/create", {"Name": "x"}, None), ("POST", "/networks/bridge/connect", {"Container": "mine"}, None),
    ("POST", "/networks/bot_graph/connect", {"Container": "theirs"}, None),
    ("POST", "/volumes/create", {"Name": "bot_x", "Labels": dict(OWN), "DriverOpts": {"device": "/"}}, None),
    ("POST", "/volumes/create", {"Name": "x", "Labels": dict(OWN)}, None),
    ("DELETE", "/images/x", None, None), ("DELETE", "/volumes/bot_graphiti_feeder_state", None, None),
    ("DELETE", "/networks/bot_graph", None, None), ("PUT", "/containers/mine/archive", None, None),
    ("GET", "/containers/mine/archive", None, None), ("GET", "/containers/mine/export", None, None),
    ("GET", "/images/get", None, None), ("GET", "/images/x/get", None, None), ("GET", "/secrets", None, None),
    ("POST", "/swarm/init", {}, None), ("POST", "/plugins/pull", None, None), ("POST", "/session", None, None),
    ("PATCH", "/containers/mine", None, None),
])
def test_everything_else_is_refused(method, path, body, query):
    assert decide(method, path, body, query) != ""


def test_split_target():
    assert proxy.split_target("/v1.47/containers/json?all=1") == ("/containers/json", {"all": "1"})
    assert proxy.split_target("/_ping") == ("/_ping", {})
    assert proxy.split_target("/containers/create/") == ("/containers/create", {})
    for bad in ("/containers/../x", "/containers/a%2Fb/json", "/v1.47//containers", "containers", "/a/%2e%2e/b"):
        assert proxy.split_target(bad) is None, bad


# ----------------------------------------------------------------------------- over a socket

class FakeDaemon(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class FakeHandler(socketserver.BaseRequestHandler):
    seen: list = []

    def handle(self):
        data = b""
        while b"\r\n\r\n" not in data:
            data += self.request.recv(65536)
        head = data.decode("latin-1")
        line = head.split("\r\n")[0]
        FakeHandler.seen.append(head)
        if "/containers/mine/json" in line:
            body = json.dumps({"Config": {"Labels": OWN}}).encode()
        elif "/json" in line:
            body = json.dumps({"Config": {"Labels": {}}}).encode()
        else:
            body = b'{"ok":true}'
        if "attach" in line:
            self.request.sendall(b"HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n")
            self.request.sendall(b"echo:" + (data.partition(b"\r\n\r\n")[2] or self.request.recv(100)))
            return
        self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)


@pytest.fixture
def running(tmp_path, monkeypatch):
    sock = str(tmp_path / "d.sock")
    daemon = FakeDaemon(sock, FakeHandler)
    FakeHandler.seen = []
    monkeypatch.setattr(proxy, "UPSTREAM", sock)
    proxy.Handler.policy = proxy.Policy("bot", ["/opt/bot"], realpath=lambda p: p)
    server = proxy.Server(("127.0.0.1", 0), proxy.Handler)
    for s in (daemon, server):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    daemon.shutdown()


def call(port, request: bytes, more: bytes = b"") -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(request)
        if more:
            s.sendall(more)
        out = b""
        try:
            while chunk := s.recv(65536):
                out += chunk
                if more and b"echo:" in out:
                    break
        except socket.timeout:
            pass
        return out


def test_proxy_forwards_allowed_and_blocks_denied(running):
    ok = call(running, b"GET /v1.47/version HTTP/1.1\r\nHost: d\r\n\r\n")
    assert ok.startswith(b"HTTP/1.1 200") and b'{"ok":true}' in ok
    assert "Connection: close" in FakeHandler.seen[-1]
    seen = len(FakeHandler.seen)
    denied = call(running, b"POST /containers/theirs/start HTTP/1.1\r\nHost: d\r\nContent-Length: 0\r\n\r\n")
    assert denied.startswith(b"HTTP/1.1 403")
    assert all("/start" not in h for h in FakeHandler.seen[seen:])       # only the label lookup went upstream
    body = json.dumps(create(Privileged=True)).encode()
    denied = call(running, b"POST /containers/create HTTP/1.1\r\nHost: d\r\nContent-Type: application/json\r\n"
                           b"Content-Length: %d\r\n\r\n" % len(body) + body)
    assert denied.startswith(b"HTTP/1.1 403") and b"privileged" in denied


def test_proxy_refuses_a_second_request_and_streamed_bodies(running):
    two = call(running, b"GET /version HTTP/1.1\r\nHost: d\r\n\r\nPOST /containers/theirs/start HTTP/1.1\r\n\r\n")
    assert two.startswith(b"HTTP/1.1 400")
    chunked = call(running, b"POST /containers/create HTTP/1.1\r\nHost: d\r\nTransfer-Encoding: chunked\r\n\r\n")
    assert chunked.startswith(b"HTTP/1.1 400")


def test_proxy_relays_a_hijacked_stream(running):
    out = call(running, b"POST /containers/mine/attach?stream=1 HTTP/1.1\r\nHost: d\r\nConnection: Upgrade\r\n"
                        b"Upgrade: tcp\r\nContent-Length: 0\r\n\r\n", more=b"hello")
    assert out.startswith(b"HTTP/1.1 101") and b"echo:hello" in out


DIGEST = "sha256:" + "ab" * 32


def test_stable_package_can_only_restore_the_locked_service_and_version(tmp_path):
    p = proxy.Policy("bot", [str(tmp_path)])
    repo = "ghcr.io/jagajaga/suslik/graph-tools"
    stable = "ghcr.io/jagajaga/suslik/images"
    version = tmp_path / "VERSION"
    lock = tmp_path / "images.lock"
    pin = f"graph-tools {repo}@{DIGEST}\n"

    def tag(src=stable, digest=DIGEST, destination=repo, target="v1.2.3"):
        return p.decide("POST", f"/images/{src}@{digest}/tag", {"repo": destination, "tag": target}, None, labels)

    assert tag() != ""
    version.write_text("1.2.3\n")
    assert tag() != ""
    lock.write_text("# release images\n" + pin)
    assert tag() == ""
    assert tag(src=stable + "-dev") != ""
    assert tag(src="ghcr.io/another/suslik/images") != ""
    assert tag(digest="sha256:" + "f" * 64) != ""
    assert tag(destination="ghcr.io/jagajaga/suslik/scheduler") != ""
    assert tag(target="latest") != ""
    version.write_text("1.2.4\n")
    assert tag() != "" and tag(target="v1.2.4") == ""
    lock.write_text(pin + pin)
    assert tag(target="v1.2.4") != ""
    lock.write_text(pin.replace("jagajaga", "another"))
    assert tag(destination=repo.replace("jagajaga", "another"), target="v1.2.4") != ""


def test_tag_request_must_have_one_unambiguous_destination():
    path = f"/images/ghcr.io/jagajaga/suslik/images@{DIGEST}/tag"
    target = path + "?repo=ghcr.io%2Fjagajaga%2Fsuslik%2Fgraph-tools&tag=v1"
    assert proxy.split_target(target) == (path, {"repo": "ghcr.io/jagajaga/suslik/graph-tools", "tag": "v1"})
    assert proxy.split_target(target + "&repo=another") is None
    assert proxy.split_target(target + "&tag=") is None


def test_an_image_pulled_by_digest_may_be_tagged_with_its_own_repository_only():
    src = f"/images/ghcr.io/jagajaga/suslik-scheduler@{DIGEST}/tag"
    assert decide("POST", src, None, {"repo": "ghcr.io/jagajaga/suslik-scheduler", "tag": "v1.2.3"}) == ""
    # another repository's name: an image could pass for another (say, the scheduler)
    assert decide("POST", src, None, {"repo": "ghcr.io/jagajaga/suslik-gateway", "tag": "v1"}) != ""
    assert decide("POST", src, None, {"repo": "ghcr.io/jagajaga/suslik-scheduler"}) != ""
    assert decide("POST", src, None, {"repo": "ghcr.io/jagajaga/suslik-scheduler", "tag": "x y"}) != ""
    # a tag-named source can be anything already on the machine
    assert decide("POST", "/images/evil:latest/tag", None, {"repo": "evil", "tag": "v2"}) != ""
    assert decide("POST", "/images/ghcr.io/jagajaga/suslik-scheduler:v1/tag", None,
                  {"repo": "ghcr.io/jagajaga/suslik-scheduler", "tag": "v2"}) != ""


# ── the connector sandbox (spec §6): a container on <project>_cx-sandbox has exactly one shape ──────
SB = proxy.Policy("bot", ["/opt/bot", "/srv/data"], realpath=lambda p: p, connectors_root="/srv/data/connectors",
                  engine_paths=["/opt/bot/connectors/engine", "/opt/bot/connectors/schema.json"])


def sandbox(**over):
    body = {"Image": "x", "User": "65534:65534", "Labels": {**OWN, "suslik.connector": "oura"},
            "NetworkingConfig": {"EndpointsConfig": {"bot_cx-sandbox": {}}},
            "HostConfig": {"ReadonlyRootfs": True, "SecurityOpt": ["no-new-privileges:true"], "CapDrop": ["ALL"],
                           "NetworkMode": "bot_cx-sandbox", "Memory": 268435456, "MemorySwap": 268435456,
                           "NanoCpus": 500000000, "PidsLimit": 64, "Tmpfs": {"/tmp": "rw,noexec,size=16m"},
                           "Binds": ["/opt/bot/connectors/engine:/app/connectors/engine:ro",
                                     "/opt/bot/connectors/schema.json:/app/connectors/schema.json:ro",
                                     "/srv/data/connectors/oura/definition.json:/def/connector.json:ro",
                                     "/srv/data/connectors/oura/state:/state:rw",
                                     "/srv/data/connectors/oura/out:/out:rw"]}}
    for key, value in over.items():
        if key in body["HostConfig"] or key in ("Binds", "PidsLimit", "Memory", "ReadonlyRootfs", "NetworkMode"):
            body["HostConfig"][key] = value
        else:
            body[key] = value
    return body


def test_the_connector_sandbox_shape_is_allowed():
    assert SB.decide("POST", "/containers/create", {}, sandbox(), labels) == ""


@pytest.mark.parametrize("over", [
    {"ReadonlyRootfs": False},
    {"User": "0:0"}, {"User": "nobody"},
    {"PidsLimit": 0}, {"PidsLimit": 65},
    {"Memory": 536870912}, {"Memory": 0},
    {"NetworkMode": "bot_graph"},
    {"Binds": ["/srv/data/connectors/oura/state:/state:rw", "/srv/data/other:/x:rw"]},
    {"Binds": ["/srv/data/connectors/oura/sealed:/sealed:rw"]},
    {"Binds": ["/srv/data/connectors/other/state:/state:rw"]},
    {"Binds": ["/srv/data/connectors/oura/state:/state:ro"]},
    {"Binds": ["/opt/bot/connectors/engine:/app/connectors/engine:rw"]},
    {"Binds": ["/opt/bot/secrets.env:/app/secrets.env:ro"]},
])
def test_a_looser_connector_sandbox_is_refused(over):
    assert SB.decide("POST", "/containers/create", {}, sandbox(**over), labels) != ""


def test_a_second_network_and_missing_no_new_privileges_are_refused_for_a_sandbox():
    body = sandbox()
    body["NetworkingConfig"]["EndpointsConfig"]["bot_graph"] = {}
    assert SB.create_ok(body) != ""
    body = sandbox()
    body["HostConfig"]["SecurityOpt"] = []
    assert SB.create_ok(body) != ""


def test_the_proxy_without_connector_roots_creates_no_sandbox():
    assert "not configured" in P.create_ok(sandbox())


def test_a_catalog_connectors_own_modules_are_allowed_read_only_under_def():
    body = sandbox()
    body["HostConfig"]["Binds"] += ["/srv/data/connectors/oura/adapter.py:/def/adapter.py:ro",
                                    "/srv/data/connectors/oura/garmin_monitor.py:/def/garmin_monitor.py:ro"]
    assert SB.decide("POST", "/containers/create", {}, body, labels) == ""


@pytest.mark.parametrize("bind", [
    "/srv/data/connectors/oura/adapter.py:/def/adapter.py:rw",                 # writable
    "/srv/data/connectors/oura/adapter.py:/app/adapter.py:ro",                 # not under /def
    "/srv/data/connectors/oura/adapter.py:/def/other.py:ro",                   # a name that is not its own
    "/srv/data/connectors/other/adapter.py:/def/adapter.py:ro",                # another connector's
    "/srv/data/connectors/oura/sealed/adapter.py:/def/adapter.py:ro",          # not in its own directory
    "/srv/data/connectors/oura/Adapter.py:/def/Adapter.py:ro",                 # not a module name
    "/srv/data/connectors/oura/adapter.sh:/def/adapter.sh:ro",
])
def test_no_other_module_bind_is_allowed_for_a_sandbox(bind):
    body = sandbox()
    body["HostConfig"]["Binds"] += [bind]
    assert SB.decide("POST", "/containers/create", {}, body, labels) != ""


# ── an extension's container (the one extension standard §8.1, §8.2, D8, D11): by its label, one policy ──────────
# registry.json's extensions[] as the proxy reads them: stores with their resolved paths, exports, keys, the service.
# The service's body is the fixture fragment itself (tests/fixtures/extensions/tree/catalog/recorder/compose.yml) as
# compose hands it to Docker (tests/extension_fragments.py).
import extension_fragments  # noqa: E402

CROOT = "/srv/data/home/.local/state/suslik/connectors"
FRAGMENT_ENV = {"DATA_DIR": "/srv/data", "VAULT_HOST_DIR": "/srv/vault", "STATE_DIR": "/opt/bot/state",
                "PUID": "1000", "PGID": "1000"}
FRAGMENT = os.path.join(ROOT, "tests", "fixtures", "extensions", "tree", "catalog", "recorder", "compose.yml")
EXTS = [
    {"id": "recorder", "place": "catalog", "keys": ["RECORDER_UPLOAD_TOKEN"],
     "stores": [{"name": "inbox", "at": "state", "path": f"{CROOT}/recorder/state", "seal": "live"},
                {"name": "notes", "at": "vault:Meetings", "path": "/srv/vault/Meetings"}],
     "exports": [], "service": {"name": "recorder", "inbound": "/upload"}},
    {"id": "chatapp", "place": "catalog", "keys": ["CHAT_API_ID"],
     "stores": [{"name": "session", "at": "state", "path": f"{CROOT}/chatapp/state", "seal": "at-rest"},
                {"name": "archive", "at": {"setting": "CHAT_BACKUP_DIR", "default": "data:chat-backup"},
                 "path": "/srv/data/chat-backup"}],
     "exports": [{"name": "chat-archive", "store": "archive", "readers": ["recorder", "gateway:dossier"]}],
     "service": None},
    {"id": "notebook", "place": "platform", "keys": [], "stores": [
        {"name": "vault", "at": {"setting": "VAULT_HOST_DIR", "default": "data:vault"}, "path": "/srv/vault"},
        {"name": "pages", "at": "data:notebook", "path": "/srv/data/notebook"}], "exports": [], "service": None},
    {"id": "my-notes", "place": "custom", "keys": [], "stores": [
        {"name": "x", "at": "data:mine", "path": "/srv/data/mine"}],
     "exports": [{"name": "mine", "store": "x", "readers": ["recorder"]}], "service": None},
]


def _policy(exts=EXTS, **kw):
    return proxy.Policy("bot", ["/opt/bot", "/srv/vault", "/srv/data"], realpath=kw.pop("realpath", lambda p: p),
                        connectors_root=CROOT, extensions=lambda: exts, puid="1000:1000",
                        ext_secrets="/opt/bot/state/secrets", **kw)


EX = _policy()
GB = 1024 ** 3


def service(**over):
    with open(FRAGMENT, encoding="utf-8") as f:
        doc = extension_fragments.load(f.read(), FRAGMENT_ENV)
    return _apply(extension_fragments.create_body(doc, "recorder", "bot"), over)


def _apply(body, over):
    for key, value in over.items():
        if key in ("User", "Env", "Healthcheck", "Labels", "NetworkingConfig"):
            body[key] = value
        else:
            body["HostConfig"][key] = value
    return body


def job(**over):
    """A job of chatapp: no vault store, so the sandbox's user; one network; no healthcheck or restart needed."""
    body = service()
    body.update(User="65534:65534", Labels={**OWN, "suslik.extension": "chatapp"},
                NetworkingConfig={"EndpointsConfig": {"bot_cx-sandbox": {}}})
    body.pop("Healthcheck")
    hc = body["HostConfig"]
    hc.pop("RestartPolicy")
    hc.update(Binds=[f"{CROOT}/chatapp/state:/state:rw", "/srv/data/chat-backup:/archive:rw"], Mounts=[])
    return _apply(body, over)


def test_the_fixture_fragments_service_is_allowed():
    assert EX.decide("POST", "/containers/create", {}, service(), labels) == ""
    reads = service()
    reads["HostConfig"]["Binds"] += ["/srv/data/chat-backup:/chat:ro", "/srv/data/chat-backup/2026:/y:ro"]
    assert EX.create_ok(reads) == ""                                   # an export it reads, read-only
    assert EX.decide("POST", "/containers/create", {}, job(), labels) == ""
    assert EX.create_ok(job(Memory=2 * GB, NanoCpus=2_000_000_000, PidsLimit=256)) == ""


@pytest.mark.parametrize("over,reason", [
    ({"ReadonlyRootfs": False}, "read-only root"),
    ({"Binds": [f"{CROOT}/recorder/state:/inbox:rw", f"{CROOT}/chatapp/state:/x:ro"]}, "not its own"),
    ({"Binds": ["/srv/data/chat-backup:/chat:rw"]}, "not its own"),                   # an export, writable
    ({"Binds": ["/srv/data/mine:/mine:ro"]}, "not its own"),                          # exported by his own: no
    ({"Binds": ["/srv/vault/Other:/notes:rw"]}, "not its own"),                       # the vault, not its folder
    ({"Binds": [f"{CROOT}/recorder/sealed:/s:ro"]}, "sealed"),
    ({"Env": ["RECORDER_UPLOAD_TOKEN=invented"]}, "environment"),
    ({"Env": ["CHAT_API_ID=invented"]}, "environment"),                               # any extension's key
    ({"NetworkingConfig": {"EndpointsConfig": {"bot_cx-sandbox": {}, "bot_edge": {}, "bot_graph": {}}}}, "networks"),
    ({"User": "0:0"}, "runs as"),
    ({"User": ""}, "runs as"),
    ({"Healthcheck": None}, "healthcheck"),
    ({"Healthcheck": {"Test": ["NONE"]}}, "healthcheck"),
    ({"Memory": 5 * GB}, "4 GB"),
    ({"Memory": 0}, "4 GB"),
    ({"NanoCpus": 3_000_000_000}, "2 CPU"),
    ({"PidsLimit": 513}, "512"),
    ({"RestartPolicy": {"Name": "always"}}, "unless-stopped"),
    ({"CapDrop": []}, "capabilit"),
    ({"GroupAdd": ["999"]}, "group"),
    ({"Tmpfs": {"/tmp": "rw"}}, "/tmp"),
    ({"Tmpfs": {"/tmp": "rw,exec,size=noexecutable"}}, "/tmp"),
    ({"Tmpfs": {"/tmp": "noexec", "/run": "rw"}}, "/tmp"),
    ({"Binds": ["/var/run/docker.sock:/var/run/docker.sock"]}, "docker.sock"),      # refused before the shape
    ({"Binds": [f"{CROOT}/recorder/state/sock:/var/run/docker.sock:rw"]}, "docker socket"),
    ({"Mounts": [{"Type": "bind", "Source": "/opt/bot/state/secrets/ext-chatapp/CHAT_API_ID",
                  "Target": "/run/secrets/CHAT_API_ID", "ReadOnly": True}]}, "key file"),
    ({"Mounts": [{"Type": "bind", "Source": "/opt/bot/state/secrets/ext-recorder/RECORDER_UPLOAD_TOKEN",
                  "Target": "/run/secrets/RECORDER_UPLOAD_TOKEN", "ReadOnly": False}]}, "key file"),
    ({"Mounts": [{"Type": "bind", "Source": "/opt/bot/state/secrets/gateway.env",
                  "Target": "/run/secrets/x", "ReadOnly": True}]}, "key file"),
    ({"Mounts": [{"Type": "volume", "Source": "bot_state", "Target": "/state"}]}, "not its own"),
    ({"PortBindings": {"8000/tcp": [{"HostPort": "8000"}]}}, "port"),
])
def test_a_looser_service_is_refused_with_its_reason(over, reason):
    got = EX.create_ok(service(**over))
    assert reason in got, got


@pytest.mark.parametrize("over,reason", [
    ({"Memory": 3 * GB}, "2 GB"),
    ({"PidsLimit": 300}, "256"),
    ({"User": "1000:1000"}, "runs as"),                                 # no vault store: not the owner's user
    ({"NetworkingConfig": {"EndpointsConfig": {"bot_cx-sandbox": {}, "bot_edge": {}}}}, "networks"),   # no inbound
    ({"Binds": ["/srv/vault/Meetings:/notes:ro"]}, "not its own"),      # another extension's store
])
def test_a_looser_job_is_refused_with_its_reason(over, reason):
    got = EX.create_ok(job(**over))
    assert reason in got, got


def test_the_owners_user_needs_a_vault_store_it_writes():
    reads = service(Binds=[f"{CROOT}/recorder/state:/inbox:rw", "/srv/vault/Meetings:/notes:ro"])
    assert "runs as" in EX.create_ok(reads)
    reads["User"] = "65534:65534"
    assert EX.create_ok(reads) == ""


def test_a_one_off_run_of_the_service_is_held_to_a_jobs_limits():
    body = service(Memory=3 * GB)
    assert EX.create_ok(body) == ""
    body["Labels"]["com.docker.compose.oneoff"] = "True"
    assert "2 GB" in EX.create_ok(body)


def test_an_extension_container_names_a_catalog_extension_the_registry_lists():
    for name in ("", "missing", "notebook", "my-notes", "Bad/Id"):
        body = service(Labels={**OWN, "suslik.extension": name})
        assert EX.create_ok(body) != "", name
    both = service(Labels={**OWN, "suslik.extension": "recorder", "suslik.connector": "recorder"})
    assert "not both" in EX.create_ok(both)


def test_without_the_registry_no_extension_container_is_created():
    assert "not configured" in P.create_ok(service())
    broken = _policy(exts=None)
    assert "registry" in broken.create_ok(service())


def test_the_registry_is_read_once_per_request():
    reads = []
    pol = proxy.Policy("bot", ["/opt/bot", "/srv/vault", "/srv/data"], realpath=lambda p: p, connectors_root=CROOT,
                       extensions=lambda: reads.append(1) or EXTS, puid="1000:1000", ext_secrets="/opt/bot/state/secrets")
    assert pol.create_ok(service()) == "" and reads == [1]


def test_a_bind_that_links_into_another_extensions_store_is_refused():
    links = {f"{CROOT}/recorder/state/link": f"{CROOT}/chatapp/state"}
    pol = _policy(realpath=lambda p: links.get(p, p))
    assert "not its own" in pol.create_ok(service(Binds=[f"{CROOT}/recorder/state/link:/inbox:rw"]))


def test_a_store_inside_another_or_too_wide_is_no_boundary():
    stores = [*EXTS[0]["stores"], {"name": "all", "at": "data:x", "path": "/srv/data/chat-backup/in"}]
    pol = _policy(exts=[dict(EXTS[0], stores=stores), *EXTS[1:]])
    # recorder's own store inside chatapp's archive: binding it reaches chatapp's files (read-only it is an export)
    assert "not its own" in pol.create_ok(service(Binds=["/srv/data/chat-backup/in:/x:rw"]))
    assert pol.create_ok(service(Binds=["/srv/data/chat-backup/in:/x:ro"], User="65534:65534")) == ""
    for path in ("/srv/data", "/srv/data/home/.local/state/suslik", CROOT):
        pol = _policy(exts=[dict(EXTS[0], stores=[*EXTS[0]["stores"], {"name": "all", "at": "data:x", "path": path}]),
                            *EXTS[1:]])
        assert "not its own" in pol.create_ok(service(Binds=[f"{path}/whatever:/x:rw"])), path


def test_a_live_store_is_bound_into_its_own_containers_only():
    """§8.2.1: recorder's inbox is live: not the scheduler's jobs, not another extension, not a plain container."""
    assert "live store of recorder" in EX.create_ok(create(Binds=[f"{CROOT}/recorder/state:/x:ro"]))
    assert "live store of recorder" in EX.create_ok(create(Binds=[f"{CROOT}/recorder/state/sub:/x:ro"]))
    assert "live store of recorder" in EX.create_ok(create(Binds=[f"{CROOT}:/x:ro"]))            # holding it
    assert "live store of recorder" in EX.create_ok(job(Binds=[f"{CROOT}/recorder/state:/x:ro"]))
    assert EX.create_ok(create(Binds=[f"{CROOT}/chatapp/state:/x:ro"])) == ""                   # at-rest: not this rule
    assert EX.create_ok(service()) == ""


def _look():
    lab = {**LABELS, ("containers", "rec"): {**OWN, "suslik.extension": "recorder"},
           ("containers", "chat"): {**OWN, "suslik.extension": "chatapp"},
           ("containers", "sb"): {**OWN, "suslik.connector": "oura"},
           ("networks", "n-edge"): {**OWN, "com.docker.compose.network": "edge"},
           ("networks", "n-sandbox"): {**OWN, "com.docker.compose.network": "cx-sandbox"},
           ("networks", "n-graph"): {**OWN, "com.docker.compose.network": "edge"},       # a forged label
           (proxy.NETWORK_NAME, "n-edge"): {"Name": "bot_edge"},
           (proxy.NETWORK_NAME, "n-sandbox"): {"Name": "bot_cx-sandbox"},
           (proxy.NETWORK_NAME, "n-graph"): {"Name": "bot_graph"}}
    return lambda kind, ident: lab.get((kind, ident))


def test_an_extension_container_joins_no_further_network_later():
    look = _look()

    def connect(net, c):
        return EX.decide("POST", f"/networks/{net}/connect", {}, {"Container": c}, look)
    assert connect("n-edge", "rec") == ""
    assert connect("n-sandbox", "chat") == ""
    assert "networks" in connect("n-edge", "chat")
    assert "networks" in connect("n-graph", "rec")                     # its label says edge; its name does not
    assert connect("n-graph", "mine") == ""                            # a plain container: as before
    assert "cx-sandbox" in connect("n-sandbox", "mine")               # nothing else joins the sandbox later
    assert "sandbox" in connect("n-graph", "sb")                       # nor does a sandbox join anything


def test_the_sandbox_policy_is_unchanged_beside_it():
    assert SB.decide("POST", "/containers/create", {}, sandbox(), labels) == ""
    assert SB.create_ok(sandbox(Tmpfs={"/tmp": "rw,size=16m,noexecute"})) != ""      # the option itself, parsed


def test_the_proxy_reads_the_extensions_from_registry_json(tmp_path):
    (tmp_path / "registry.json").write_text(json.dumps({"v": 2, "extensions": EXTS, "connectors": []}))
    assert proxy.registry_extensions(str(tmp_path / "registry.json"))() == EXTS
    (tmp_path / "registry.json").write_text("[]")                       # a v1 list: no extensions there
    assert proxy.registry_extensions(str(tmp_path / "registry.json"))() is None
    assert proxy.registry_extensions(str(tmp_path / "missing.json"))() is None


# ── a job's container may run for hours without a word on its wait or attach call ───────────────────────────────────
@pytest.mark.parametrize("path, upgrade", [("/containers/abc/wait", False), ("/v1.47/containers/abc/wait", False),
                                           ("/v1.47/containers/abc/attach", False), ("/v1.47/containers/abc/start", True)])
def test_a_containers_wait_and_attach_have_no_idle_limit(path, upgrade):
    assert proxy.idle_limit(path, upgrade) is None


@pytest.mark.parametrize("path", ["/containers/abc/json", "/v1.47/containers/abc/logs", "/v1.47/images/json",
                                  "/containers/wait/json"])
def test_other_calls_keep_the_idle_limit(path):
    assert proxy.idle_limit(path, False) == proxy.IDLE_S == 3600


def _relay_outcome(idle, upstream_after):
    """Relay a call whose daemon answers only after `upstream_after` s; what the client got."""
    client, client_far = socket.socketpair()
    up, up_far = socket.socketpair()
    t = threading.Thread(target=proxy.Handler._relay, args=(client, up, False), kwargs={"idle": idle})
    t.start()
    daemon = threading.Timer(upstream_after, lambda: (up_far.sendall(b'{"StatusCode":0}'), up_far.close()))
    daemon.start()
    t.join(5)
    daemon.join(5)
    client.close()
    client_far.settimeout(1)
    try:
        return client_far.recv(100)
    finally:
        client_far.close()
        up.close()


def test_a_silent_wait_is_relayed_when_the_container_ends():
    # the 2026-11-30 failure: the daily backup's wait was cut after an hour of silence ("unexpected EOF")
    assert _relay_outcome(None, 0.3) == b'{"StatusCode":0}'
    assert _relay_outcome(0.05, 0.3) == b""


# ----------------------------------------------------------------------------- removing the gateway's own images

CUR, PREV, OLDER = "mybot/openclaw-browser:2026.11.4", "mybot/openclaw-browser:2026.10.9", "mybot/openclaw-browser:2026.11.4-rehearsal"
IMAGES = {CUR: {"Id": "sha256:" + "a" * 64, "RepoTags": [CUR]},
          PREV: {"Id": "sha256:" + "b" * 64, "RepoTags": [PREV]},
          OLDER: {"Id": "sha256:" + "c" * 64, "RepoTags": [OLDER]},
          "mybot/openclaw-browser:stopped": {"Id": "sha256:" + "d" * 64, "RepoTags": ["mybot/openclaw-browser:stopped"]},
          "mybot/openclaw-browser:shared": {"Id": "sha256:" + "e" * 64,
                                            "RepoTags": ["mybot/openclaw-browser:shared", "mybot/scheduler:latest"]},
          "mybot/scheduler:prev": {"Id": "sha256:" + "f" * 64, "RepoTags": ["mybot/scheduler:prev"]},
          "9" * 12: {"Id": "sha256:" + "9" * 64, "RepoTags": []}}
for _info in list(IMAGES.values()):
    IMAGES[_info["Id"]] = IMAGES[_info["Id"][7:19]] = _info


class FakeImages:
    def __init__(self, used=("sha256:" + "a" * 64, "sha256:" + "d" * 64)):
        self.used = set(used) if used is not None else None

    def inspect(self, ref):
        return IMAGES.get(ref)

    def in_use(self):                                   # every container, the stopped ones too
        return self.used


def image_policy(env_text, tmp_path):
    path = tmp_path / "instance.env"
    if env_text is not None:
        path.write_text(env_text)
    return proxy.Policy("bot", ["/opt/bot"], realpath=lambda p: p, kept_images=proxy.kept_images(str(path)))


KEPT_ENV = f"# settings\nOPENCLAW_IMAGE={CUR}\nOPENCLAW_IMAGE_PREVIOUS=\"{PREV}\"\n"


def rm(policy, ref, query=None, images=None):
    return policy.decide("DELETE", f"/images/{ref}", query or {}, None, labels,
                         FakeImages() if images is None else images)


@pytest.mark.parametrize("query", [{}, {"force": "0", "noprune": "0"}, {"force": "false"}, {"noprune": "1"}])
def test_a_leftover_gateway_image_may_be_removed_by_tag_or_id(tmp_path, query):
    p = image_policy(KEPT_ENV, tmp_path)
    assert rm(p, OLDER, query) == ""
    assert rm(p, "sha256:" + "c" * 64, query) == "" and rm(p, "c" * 12, query) == ""


@pytest.mark.parametrize("ref,needle", [
    ("mybot/scheduler:prev", "not an image of"),                    # another repository, by name
    ("f" * 12, "not an image of mybot/openclaw-browser only"),        # ... and by id
    ("9" * 12, "not an image of mybot/openclaw-browser only"),        # an untagged image: whose, nobody can say
    ("mybot/openclaw-browser:shared", "only"),                       # shared with another repository's tag
    ("docker.io/mybot/openclaw-browser:x", "not an image of"),
    ("mybot/openclaw-browser:nope", "no such image"),
    (CUR, "the gateway runs"), ("a" * 12, "the gateway runs"),        # the current image, by name or id
    (PREV, "roll back"),                                             # the one a rollback needs
    ("mybot/openclaw-browser:stopped", "a container uses"),          # a stopped container's image
])
def test_an_image_that_is_not_a_free_leftover_is_never_removed(tmp_path, ref, needle):
    assert needle in rm(image_policy(KEPT_ENV, tmp_path), ref)


@pytest.mark.parametrize("query", [{"force": "1"}, {"force": "true"}, {"force": "True"}, {"prune": "1"},
                                   {"filters": "{}"}])
def test_a_forced_remove_is_refused(tmp_path, query):
    assert "never forced" in rm(image_policy(KEPT_ENV, tmp_path), OLDER, query)


def test_prune_and_volumes_stay_refused(tmp_path):
    p = image_policy(KEPT_ENV, tmp_path)
    for method, path in (("POST", "/images/prune"), ("POST", "/build/prune"), ("POST", "/volumes/prune"),
                         ("POST", "/containers/prune"), ("DELETE", "/volumes/bot_x"), ("POST", "/system/prune")):
        assert p.decide(method, path, {}, None, labels, FakeImages()) != "", path


def test_without_knowing_what_runs_nothing_is_removed(tmp_path):
    assert "not known" in rm(image_policy(None, tmp_path), OLDER)                       # no settings file
    assert "not known" in rm(image_policy("OPENCLAW_IMAGE=\n", tmp_path), OLDER)       # no current image
    assert "not known" in rm(image_policy(f"OPENCLAW_IMAGE_PREVIOUS={PREV}\n", tmp_path), OLDER)
    assert "not known" in rm(proxy.Policy("bot", ["/opt/bot"], realpath=lambda p: p), OLDER)
    assert "cannot be looked up" in rm(image_policy(KEPT_ENV, tmp_path), OLDER, images=FakeImages(used=None))
    assert "cannot be looked up" in image_policy(KEPT_ENV, tmp_path).decide(
        "DELETE", f"/images/{OLDER}", {}, None, labels)                                   # no image lookups at all


def test_the_kept_images_are_read_at_each_remove(tmp_path):
    p = image_policy(f"OPENCLAW_IMAGE={OLDER}\n", tmp_path)
    assert rm(p, OLDER) != "" and rm(p, PREV) == ""
    (tmp_path / "instance.env").write_text(KEPT_ENV)
    assert rm(p, OLDER) == "" and rm(p, PREV) != ""


def test_the_proxy_reads_the_kept_images_from_the_settings_file():
    import yaml
    with open(os.path.join(ROOT, "stack", "compose.yml")) as f:
        env = yaml.safe_load(f)["services"]["docker-proxy"]["environment"]
    assert env["PROXY_INSTANCE_ENV"] == "${PROJECT_ROOT}/config/instance.env"
    assert env["PROXY_BIND_ROOTS"].split(":")[0] == "${PROJECT_ROOT}"


# ----------------------------------------------------------------------------- a name given back (image_names.py)

GONE, RUNS, OTHER = "mybot/scheduler", "sha256:" + "e" * 64, "sha256:" + "f" * 64


class NameImages:
    def __init__(self, made=None, exists=False):
        self.made = {f"{GONE}:latest": {RUNS}} if made is None else made
        self._exists, self.asked = exists, []

    def made_from(self, project):
        self.asked.append(project)
        return self.made

    def exists(self, name):
        return self._exists


def give_back(image=RUNS, query=None, images=None, policy=P):
    return policy.decide("POST", f"/images/{image}/tag", {"repo": GONE, "tag": "latest"} if query is None else query,
                         None, labels, NameImages() if images is None else images)


def test_a_name_goes_back_only_on_the_image_a_container_of_this_project_was_made_from_under_it():
    images = NameImages()
    assert give_back(images=images) == "" and images.asked == ["bot"]
    assert "no container" in give_back(OTHER)                                    # another image
    assert "no container" in give_back(query={"repo": "mybot/gateway", "tag": "latest"})   # another name
    assert "no container" in give_back(query={"repo": GONE, "tag": "v2"})
    assert "no container" in give_back(images=NameImages(made={}))               # no container of this project


def test_a_name_that_exists_never_moves_and_without_lookups_nothing_is_named():
    assert "already" in give_back(images=NameImages(exists=True))
    assert "cannot be looked up" in give_back(images=NameImages(exists=None))
    assert "cannot be looked up" in give_back(images=_no_lookups())
    assert "cannot be looked up" in P.decide("POST", f"/images/{RUNS}/tag", {"repo": GONE, "tag": "latest"}, None, labels)


def _no_lookups():
    n = NameImages()
    n.made_from = lambda project: None
    return n


def test_a_name_given_back_takes_no_other_parameter_and_a_short_id_keeps_the_old_rules():
    assert "invalid" in give_back(query={"repo": GONE, "tag": "latest", "force": "1"})
    assert "invalid" in give_back(query={"repo": GONE, "tag": "../x"})
    assert "invalid" in give_back(query={"repo": "", "tag": "latest"})
    assert give_back(RUNS[7:19]) == "only an image pulled by digest can be tagged"   # not a full id: tag_ok
