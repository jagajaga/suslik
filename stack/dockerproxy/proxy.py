#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""A filtering proxy in front of the Docker socket, for the scheduler.

The scheduler's jobs start and restart this installation's own containers
(`docker compose run graph-tools ...`, `docker exec <gateway> ...`, `compose up -d` after a
secret changed). Handing them the raw socket would make every job root on the host. This
proxy holds the socket instead and lets through only:

  * reads (GET/HEAD), except file export from containers and images;
  * create, for a container that carries this compose project's label, is not privileged,
    shares no host namespace, adds no capability, and bind-mounts only paths under the
    installation's own directories (PROXY_BIND_ROOTS) or this project's named volumes;
  * start/stop/kill/restart/wait/attach/resize/rename/remove/exec, for containers of this project;
  * image pull, and tagging an image pulled by digest with its own repository's name; attaching this project's containers to this project's networks; creating
    this project's plain local volumes;
  * creating this project's networks: plain local bridges whose every address range lies inside the stack's
    own (PROXY_SUBNETS, the installation's STACK_NET), so a module switched on from the apps can bring the
    network it is the first to use, and no network can take an address the host routes elsewhere.

Everything else is answered 403 and logged (method, path and the reason, which names a refused
mount's source: a path, never a value).

What it does not stop is written down in docs/SECURITY.md: a job can still do anything to
the containers and data of this installation, and the check of bind sources against
symlinks is made before the daemon resolves them (a race a local writer could win).

Stdlib only. One request per connection: the upstream request is sent with
`Connection: close`, so nothing a client appends after an allowed request is interpreted;
a hijacked stream (attach, exec) is relayed as bytes.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import select
import socket
import socketserver
import sys
import urllib.parse

UPSTREAM = os.environ.get("PROXY_UPSTREAM", "/var/run/docker.sock")
PROJECT_LABEL = "com.docker.compose.project"
MAX_HEAD, MAX_BODY = 64 * 1024, 4 * 1024 * 1024

DENY_READS = re.compile(
    r"^/containers/[^/]+/(archive|export)$|^/images/get$|^/images/.+/get$|"
    r"^/(secrets|configs|swarm|nodes|services|tasks|plugins|session|grpc)(/|$)")
CONTAINER_VERBS = {"start", "stop", "kill", "restart", "wait", "attach", "resize", "rename"}
ALLOWED_CAPS = {"NET_BIND_SERVICE", "CAP_NET_BIND_SERVICE"}
# The bridge options stack/compose.yml sets (egress: members cannot reach each other).
NETWORK_OPTIONS = {"com.docker.network.bridge.enable_icc"}


class Policy:
    def __init__(self, project: str, bind_roots: list[str], realpath=os.path.realpath, subnets: list[str] = ()):
        if not project:
            raise ValueError("project name is required")
        self.project = project
        self.roots = [os.path.normpath(r) for r in bind_roots if r and os.path.isabs(r)]
        self.realpath = realpath
        self.subnets = [ipaddress.ip_network(n) for n in subnets if n]

    # -- pieces -------------------------------------------------------------------------
    def own(self, labels) -> bool:
        return isinstance(labels, dict) and labels.get(PROJECT_LABEL) == self.project

    def own_volume(self, name: str) -> bool:
        return name.startswith(self.project + "_")

    def bind_ok(self, source: str) -> bool:
        if not source.startswith("/"):
            return self.own_volume(source)
        if ".." in source.split("/"):
            return False
        real = self.realpath(os.path.normpath(source))
        return any(real == r or real.startswith(r.rstrip("/") + "/") for r in self.roots) \
            and not real.endswith("docker.sock")

    def create_ok(self, body) -> str:
        """'' when this container may be created, else the reason."""
        if not isinstance(body, dict):
            return "no JSON body"
        if not self.own(body.get("Labels")):
            return "not a container of this compose project"
        hc = body.get("HostConfig") or {}
        if hc.get("Privileged"):
            return "privileged"
        for key in ("PidMode", "IpcMode", "UTSMode", "UsernsMode", "CgroupnsMode", "NetworkMode"):
            value = str(hc.get(key) or "")
            if value == "host" or value.startswith("container:"):
                return f"{key}={value.split(':')[0]}"
        net = str(hc.get("NetworkMode") or "")
        if net not in ("", "none") and not net.startswith(self.project + "_"):
            return "network outside this project"
        for name in ((body.get("NetworkingConfig") or {}).get("EndpointsConfig") or {}):
            if not name.startswith(self.project + "_"):
                return "network outside this project"
        if not set(hc.get("CapAdd") or []) <= ALLOWED_CAPS:
            return "adds capabilities"
        for key in ("Devices", "DeviceRequests", "DeviceCgroupRules", "VolumesFrom", "Sysctls",
                    "Links", "CgroupParent"):
            if hc.get(key):
                return key
        if hc.get("Runtime") not in (None, "", "runc"):
            return "Runtime"
        opts = [str(o) for o in hc.get("SecurityOpt") or []]
        if "no-new-privileges:true" not in opts and "no-new-privileges" not in opts:
            return "no-new-privileges is missing"
        if any(o not in ("no-new-privileges:true", "no-new-privileges") for o in opts):
            return "SecurityOpt"
        for bind in hc.get("Binds") or []:
            source = str(bind).split(":")[0]
            if not self.bind_ok(source):
                return f"bind mount outside the installation's directories: {source[:200]}"
        for mount in hc.get("Mounts") or []:
            kind, source = mount.get("Type"), str(mount.get("Source") or "")
            if kind == "tmpfs" or (kind == "volume" and (not source or self.own_volume(source))):
                if (mount.get("VolumeOptions") or {}).get("DriverConfig"):
                    return "volume driver options"
                continue
            if kind == "bind" and self.bind_ok(source):
                continue
            return f"mount outside the installation's directories: {source[:200]}"
        return ""

    def inside(self, value: str) -> bool:
        try:
            net = ipaddress.ip_network(value, strict=False)
        except ValueError:
            return False
        return any(net.version == own.version and net.subnet_of(own) for own in self.subnets)

    def network_ok(self, body) -> str:
        """'' when this network may be created, else the reason."""
        if not self.subnets:
            return "no subnets are allowed (PROXY_SUBNETS)"
        if not isinstance(body, dict) or not self.own(body.get("Labels")):
            return "not a network of this project"
        if not str(body.get("Name") or "").startswith(self.project + "_"):
            return "network name"
        if body.get("Driver") not in (None, "", "bridge") or body.get("Scope") not in (None, "", "local"):
            return "only a local bridge"
        if body.get("Ingress") or body.get("ConfigOnly") or body.get("ConfigFrom") or body.get("EnableIPv6"):
            return "only a plain IPv4 bridge"
        if not set(body.get("Options") or {}) <= NETWORK_OPTIONS:
            return "network options"
        ipam = body.get("IPAM") or {}
        if ipam.get("Driver") not in (None, "", "default") or ipam.get("Options"):
            return "IPAM driver or options"
        configs = ipam.get("Config") or []
        if not configs:
            return "a network needs its subnet"
        for c in configs:
            if not isinstance(c, dict) or c.get("AuxiliaryAddresses") or c.get("AuxAddress") or not c.get("Subnet"):
                return "IPAM config"
            for key in ("Subnet", "IPRange", "Gateway"):
                if c.get(key) and not self.inside(str(c[key])):
                    return f"address outside the stack's subnets: {str(c[key])[:60]}"
        return ""

    # -- the decision -------------------------------------------------------------------
    def decide(self, method: str, path: str, query: dict, body, labels_of) -> str:
        """'' to allow, else the reason. labels_of(kind, id) -> labels dict or None."""
        if method in ("GET", "HEAD"):
            return "export is not allowed" if DENY_READS.search(path) else ""
        own_container = lambda cid: self.own(labels_of("containers", cid))        # noqa: E731
        if method == "POST":
            if path == "/containers/create":
                return self.create_ok(body)
            m = re.fullmatch(r"/containers/([^/]+)/([a-z]+)", path)
            if m and m.group(2) in CONTAINER_VERBS:
                return "" if own_container(m.group(1)) else "not a container of this project"
            if m and m.group(2) == "exec":
                if isinstance(body, dict) and body.get("Privileged"):
                    return "privileged exec"
                return "" if own_container(m.group(1)) else "not a container of this project"
            if re.fullmatch(r"/exec/[^/]+/(start|resize)", path):
                return ""
            if path == "/images/create":
                return "" if query.get("fromImage") and not query.get("fromSrc") else "only pulls"
            m = re.fullmatch(r"/images/(.+)/tag", path)
            if m:
                return tag_ok(m.group(1), query)
            if path == "/networks/create":
                return self.network_ok(body)
            m = re.fullmatch(r"/networks/([^/]+)/(connect|disconnect)", path)
            if m:
                if not self.own(labels_of("networks", m.group(1))):
                    return "not a network of this project"
                cid = body.get("Container") if isinstance(body, dict) else None
                return "" if cid and own_container(str(cid)) else "not a container of this project"
            if path == "/volumes/create":
                if not isinstance(body, dict) or not self.own(body.get("Labels")):
                    return "not a volume of this project"
                if body.get("Driver") not in (None, "", "local") or body.get("DriverOpts"):
                    return "volume driver options"
                return "" if self.own_volume(str(body.get("Name") or "")) else "volume name"
            return "not an allowed call"
        if method == "DELETE":
            m = re.fullmatch(r"/containers/([^/]+)", path)
            if m:
                return "" if own_container(m.group(1)) else "not a container of this project"
        return "not an allowed call"


DIGEST_REF = re.compile(r"^([a-z0-9][a-z0-9._/:-]*)@sha256:[0-9a-f]{64}$")


def tag_ok(source: str, query: dict) -> str:
    """'' when an image pulled by digest is given a tag of its own repository (scripts/images_lock.py:
    `<repo>@sha256:...` becomes `<repo>:<tag>`, how a release's pinned images get the names the stack
    runs), else the reason. Never another repository's name, so no image can pass for another."""
    m = DIGEST_REF.match(source)
    if not m:
        return "only an image pulled by digest can be tagged"
    if query.get("repo") != m.group(1) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", query.get("tag") or ""):
        return "a tag of another repository"
    return ""


def split_target(target: str) -> tuple[str, dict] | None:
    """('/containers/x/json', {query}) without the API version prefix; None when unusable."""
    raw, _, qs = target.partition("?")
    if "%2f" in raw.lower() or "%2e" in raw.lower() or "//" in raw or "\\" in raw:
        return None
    path = urllib.parse.unquote(raw)
    path = re.sub(r"^/v\d+\.\d+(?=/)", "", path)
    if not path.startswith("/") or ".." in path.split("/"):
        return None
    return path.rstrip("/") or "/", {k: v[-1] for k, v in urllib.parse.parse_qs(qs).items()}


# ----------------------------------------------------------------------------- transport

def _upstream() -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(UPSTREAM)
    return s


def labels_of(kind: str, ident: str):
    """Labels of a container or network, asked from the daemon itself."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", ident):
        return None
    s = _upstream()
    try:
        s.sendall(f"GET /{kind}/{ident}{'/json' if kind == 'containers' else ''} HTTP/1.0\r\n"
                  "Host: docker\r\n\r\n".encode())
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    finally:
        s.close()
    head, _, payload = data.partition(b"\r\n\r\n")
    if b" 200 " not in head.split(b"\r\n", 1)[0]:
        return None
    try:
        info = json.loads(payload)
    except ValueError:
        return None
    return (info.get("Config") or {}).get("Labels") if kind == "containers" else info.get("Labels")


class Handler(socketserver.BaseRequestHandler):
    policy: Policy

    def _reply(self, code: int, message: str) -> None:
        body = json.dumps({"message": f"docker-proxy: {message}"}).encode()
        reason = {403: "Forbidden", 400: "Bad Request", 413: "Payload Too Large"}.get(code, "Error")
        self.request.sendall(f"HTTP/1.1 {code} {reason}\r\nContent-Type: application/json\r\n"
                             f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)

    def handle(self) -> None:
        client = self.request
        client.settimeout(30)
        data = b""
        try:
            while b"\r\n\r\n" not in data:
                chunk = client.recv(65536)
                if not chunk or len(data) > MAX_HEAD:
                    return
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _version = lines[0].split(" ", 2)
            headers = [tuple(part.strip() for part in line.split(":", 1)) for line in lines[1:] if ":" in line]
            lower = {k.lower(): v for k, v in headers}
            if "chunked" in lower.get("transfer-encoding", "").lower():
                return self._reply(400, "streamed request bodies are not allowed")
            length = int(lower.get("content-length") or 0)
            if length > MAX_BODY:
                return self._reply(413, "request body too large")
            while len(rest) < length:
                chunk = client.recv(65536)
                if not chunk:
                    return
                rest += chunk
            raw_body, extra = rest[:length], rest[length:]
            upgrade = "upgrade" in lower.get("connection", "").lower()
            if extra and not upgrade:
                return self._reply(400, "one request per connection")
            parsed = split_target(target)
            if parsed is None:
                return self._reply(400, "bad path")
            path, query = parsed
            body = None
            if raw_body:
                try:
                    body = json.loads(raw_body)
                except ValueError:
                    return self._reply(400, "request body is not JSON")
            reason = self.policy.decide(method.upper(), path, query, body, labels_of)
            if reason:
                print(f"denied  {method} {path}: {reason}", flush=True)
                return self._reply(403, f"{method} {path} is not allowed here ({reason})")
        except (ValueError, OSError):
            return

        out = [f"{method} {target} HTTP/1.1"]
        out += [f"{k}: {v}" for k, v in headers if k.lower() not in ("connection", "keep-alive")]
        out.append("Connection: Upgrade" if upgrade else "Connection: close")
        try:
            up = _upstream()
        except OSError as e:
            return self._reply(502, f"cannot reach the docker socket: {e.__class__.__name__}")
        try:
            up.sendall("\r\n".join(out).encode("latin-1") + b"\r\n\r\n" + raw_body + (extra if upgrade else b""))
            client.settimeout(None)
            self._relay(client, up, two_way=upgrade)
        except OSError:
            pass
        finally:
            up.close()

    @staticmethod
    def _relay(client: socket.socket, up: socket.socket, two_way: bool) -> None:
        open_ends = {client, up}
        while up in open_ends:
            ready, _, _ = select.select(list(open_ends), [], [], 3600)
            if not ready:
                return
            for sock in ready:
                try:
                    chunk = sock.recv(65536)
                except OSError:
                    return
                if sock is up:
                    if not chunk:
                        return
                    client.sendall(chunk)
                elif not chunk:
                    if not two_way:
                        return                      # the client went away: drop the upstream call
                    open_ends.discard(client)
                    try:
                        up.shutdown(socket.SHUT_WR)
                    except OSError:
                        return
                elif two_way:
                    up.sendall(chunk)
                else:
                    return                          # bytes after a plain request: not relayed


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> int:
    project = os.environ.get("PROXY_PROJECT", "")
    roots = [r for r in os.environ.get("PROXY_BIND_ROOTS", "").split(":") if r]
    if not project or not roots:
        print("docker-proxy: PROXY_PROJECT and PROXY_BIND_ROOTS are required", file=sys.stderr)
        return 2
    subnets = [n for n in os.environ.get("PROXY_SUBNETS", "").split(",") if n]
    Handler.policy = Policy(project, roots, subnets=subnets)
    port = int(os.environ.get("PROXY_PORT", "2375"))
    with Server(("0.0.0.0", port), Handler) as server:
        print(f"docker-proxy: project {project}, {len(roots)} bind root(s), {len(subnets)} subnet(s), port {port}", flush=True)
        server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
