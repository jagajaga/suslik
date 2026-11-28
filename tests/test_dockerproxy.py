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
