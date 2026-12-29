#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""A filtering proxy in front of the Docker socket, for the scheduler.

The scheduler's jobs start and restart this installation's own containers
(`docker compose run graph-tools ...`, `docker exec <gateway> ...`, `compose up -d` after a
secret changed). Handing them the raw socket would make every job root on the host. This
proxy holds the socket instead and lets through only:

  * reads (GET/HEAD), except file export from containers and images;
  * create, for a container that carries this compose project's label, is not privileged,
    shares no host namespace (another container's network only when that is this project's), adds no capability, and bind-mounts only paths under the
    installation's own directories (PROXY_BIND_ROOTS) or this project's named volumes;
  * start/stop/kill/restart/wait/attach/resize/rename/remove/exec, for containers of this project;
  * image pull and tagging a digest in its own repository, or restoring the exact service tag
    of a release image pulled from its stable package (tag_ok)
  * giving a name back to the image a container of this project was made from under it and still runs, when
    the name names no image any more (Policy.name_restore_ok, scripts/image_names.py)
  * attaching this project's containers to this project's networks and creating this project's plain local volumes
  * the host's front-door network (PROXY_FRONT_DOOR, the installation's SUSLIK_AUTH_NETWORK), at create or later, where
    stack/optional puts some of the stack's services; never a connector sandbox or an extension's container;
  * creating this project's networks: plain local bridges whose every address range lies inside the stack's
    own (PROXY_SUBNETS, the installation's STACK_NET), so a module switched on from the apps can bring the
    network it is the first to use, and no network can take an address the host routes elsewhere;
  * removing a gateway image this installation built (Policy.image_delete_ok): a `mybot/openclaw-browser`
    tag or an id whose every tag is one, that no container (running or stopped) uses and that is neither
    the image config/instance.env names in OPENCLAW_IMAGE nor the one kept for a rollback
    (OPENCLAW_IMAGE_PREVIOUS). Never forced, never another repository, no prune.

A container on the connector sandbox network (or labelled as a connector run) must have the exact
sandbox shape (Policy.sandbox_ok): read-only root, user 65534, limits, one network, only its own
connector's directories and the engine, read-only where they must be.

A container labelled as an extension's (`suslik.extension=<id>`) must have the extension shape
(Policy.extension_ok, docs: the one extension standard §8.1, D8): read-only root, /tmp not executable,
the sandbox's user (the installation's own only when it binds a vault store), no capability, no
docker socket, cx-sandbox (and edge only for a service with an inbound path), binds only of its own
stores, the exports it reads (read-only) and its own key files, no declared key in its environment,
and limits within those of a job or a service. Its stores are read from registry.json.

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

# The connector sandbox (docs/modules/connectors.md): a container on
# `<project>_cx-sandbox`, or one labelled as a connector run, must have exactly this shape. The
# orchestrator (scripts/connectors_run.py) builds it; this policy refuses anything looser, so a bug
# there cannot loosen the sandbox.
SANDBOX_NETWORK = "cx-sandbox"
SANDBOX_LABEL = "suslik.connector"
SANDBOX_USER = "65534:65534"
SANDBOX_MEMORY_MAX = 256 * 1024 * 1024
SANDBOX_NANO_CPUS_MAX = 500_000_000
SANDBOX_PIDS_MAX = 64
# What a connector's own directory may put in the sandbox: leaf name -> (path in the container, read-only?).
SANDBOX_OWN_BINDS = {"definition.json": ("/def/connector.json", True), "transform.py": ("/def/transform.py", True),
                     "state": ("/state", False), "out": ("/out", False),
                     # an add-on's inputs: written only by the trusted side, fresh for each run (scripts/addons.py)
                     "in": ("/in", True),
                     # an add-on's libraries, unpacked by the trusted side (scripts/addon_packages.py)
                     "lib": ("/packages", True)}
SANDBOX_ENGINE_TARGET = "/app/connectors/"
# A catalog connector's Python modules (its adapter and what that imports), copied by the orchestrator beside the
# definition: any `<name>.py` of its own directory, read-only, at /def/<name>.py.
SANDBOX_MODULE = re.compile(r"[a-z][a-z0-9_]{0,31}\.py")

# An extension's own containers (the one extension standard §8.1): its jobs, and its service (the container compose
# makes for the service its description names). Limits: (memory bytes, nano-CPUs, processes, words for a refusal).
EXTENSION_LABEL = "suslik.extension"
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
COMPOSE_NETWORK_LABEL = "com.docker.compose.network"
EXTENSION_INBOUND_NETWORK = "edge"
EXTENSION_LIMITS = {"job": (2 * 1024 ** 3, 2_000_000_000, 256, "2 GB, 2 CPU and 256 processes"),
                    "service": (4 * 1024 ** 3, 2_000_000_000, 512, "4 GB, 2 CPU and 512 processes")}
EXTENSION_SECRET_TARGET = "/run/secrets/"
EXTENSION_ID = re.compile(r"[a-z][a-z0-9-]{0,63}")
COMPOSE_ONEOFF_LABEL = "com.docker.compose.oneoff"

# The one repository whose images may be removed: the gateway images this installation builds (selfadmin/selfupdate.py),
# a few GB each, left behind by a rehearsal or a failed update. The images config/instance.env keeps are never removed.
OWN_IMAGE_REPO = "mybot/openclaw-browser"
OWN_IMAGE_REF = re.compile(re.escape(OWN_IMAGE_REPO) + r":[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
IMAGE_ID_REF = re.compile(r"(sha256:)?[0-9a-f]{12,64}")
FULL_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
KEPT_IMAGE_SETTINGS = ("OPENCLAW_IMAGE", "OPENCLAW_IMAGE_PREVIOUS")
FALSE_WORDS = ("", "0", "false", "False")


def kept_images(path: str):
    """A reader of the images config/instance.env keeps (KEPT_IMAGE_SETTINGS), read at each call: the names, or None
    when the file cannot be read or names no current image (no image may then be removed)."""
    def read():
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except (OSError, ValueError):
            return None
        found = {}
        for raw in text.splitlines():
            key, sep, value = raw.strip().partition("=")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            if sep and key.strip() in KEPT_IMAGE_SETTINGS:
                found[key.strip()] = value
        if not found.get("OPENCLAW_IMAGE"):
            return None
        return [v for v in found.values() if v]
    return read
NETWORK_NAME = "network-name"            # labels_of(NETWORK_NAME, id) -> {"Name": the network's own name}


def tmp_ok(tmpfs) -> bool:
    """No memory-backed directory but /tmp, and /tmp (when there) mounted noexec (its options, parsed)."""
    if not tmpfs:
        return True
    if not isinstance(tmpfs, dict) or set(tmpfs) - {"/tmp"}:
        return False
    return "noexec" in [o.strip() for o in str(tmpfs["/tmp"]).split(",")]


def registry_extensions(path: str):
    """A reader of registry.json's `extensions` (v2), read at each call: the list, or None when the file is missing,
    unreadable or not v2 (no extension container is then allowed)."""
    def read():
        try:
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError):
            return None
        entries = doc.get("extensions") if isinstance(doc, dict) else None
        return entries if isinstance(entries, list) else None
    return read


class Policy:
    def __init__(self, project: str, bind_roots: list[str], realpath=os.path.realpath, subnets: list[str] = (),
                 connectors_root: str = "", engine_paths: list[str] = (), extensions=None, puid: str = "",
                 ext_secrets: str = "", kept_images=None, front_door: str = ""):
        if not project:
            raise ValueError("project name is required")
        self.project = project
        self.roots = [os.path.normpath(r) for r in bind_roots if r and os.path.isabs(r)]
        self.realpath = realpath
        self.subnets = [ipaddress.ip_network(n) for n in subnets if n]
        # where connectors keep their directories, and the engine files a sandbox may see (read-only)
        # resolved once here, as bind sources are when checked, so a link in the configured paths cannot make
        # the comparison miss
        self.connectors_root = self.realpath(os.path.normpath(connectors_root)) if connectors_root else ""
        self.engine_paths = [self.realpath(os.path.normpath(p)) for p in engine_paths if p]
        # the extensions (registry.json's entries, read per call; None: no extension container is allowed), the
        # installation's own user:group (a container that binds a vault store runs as it), and STATE_DIR/secrets
        self.extensions = extensions
        self.puid = puid
        self.ext_secrets = self.realpath(os.path.normpath(ext_secrets)) if ext_secrets else ""
        # the images config/instance.env keeps (a reader; None: no image may be removed)
        self.kept_images = kept_images
        # the host's front-door network (SUSLIK_AUTH_NETWORK), which stack/optional puts some of the stack's services on
        self.front_door = front_door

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

    def _network_ok(self, name: str, labels) -> bool:
        """Whether a container with these labels may be on the network `name`: this project's, or the host's front-door
        network, where stack/optional puts some of its services (without it, an app's change to one could not restart
        it); never a connector sandbox or an extension's container."""
        return name.startswith(self.project + "_") or bool(
            self.front_door and name == self.front_door and self.own(labels)
            and SANDBOX_LABEL not in labels and EXTENSION_LABEL not in labels)

    def _shares_ok(self, labels, other) -> bool:
        """Whether a container may share the network of the one labelled `other`: both this project's (whoever asks may
        already exec in that one), and neither a connector sandbox nor an extension's container."""
        return all(self.own(x) and SANDBOX_LABEL not in x and EXTENSION_LABEL not in x for x in (labels, other))

    def create_ok(self, body, labels_of=None) -> str:
        """'' when this container may be created, else the reason. labels_of: see decide."""
        if not isinstance(body, dict):
            return "no JSON body"
        if not self.own(body.get("Labels")):
            return "not a container of this compose project"
        hc = body.get("HostConfig") or {}
        if hc.get("Privileged"):
            return "privileged"
        for key in ("PidMode", "IpcMode", "UTSMode", "UsernsMode", "CgroupnsMode", "NetworkMode"):
            value = str(hc.get(key) or "")
            if key == "NetworkMode" and value.startswith("container:") and labels_of \
                    and self._shares_ok(body["Labels"], labels_of("containers", value[len("container:"):])):
                continue
            if value == "host" or value.startswith("container:"):
                return f"{key}={value.split(':')[0]}"
        net = str(hc.get("NetworkMode") or "")
        if net not in ("", "none") and not net.startswith("container:") and not self._network_ok(net, body["Labels"]):
            return "network outside this project"
        for name in ((body.get("NetworkingConfig") or {}).get("EndpointsConfig") or {}):
            if not self._network_ok(name, body["Labels"]):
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
        entries = self._entries()
        why = self.live_ok(body, hc, entries)
        if why:
            return why
        if EXTENSION_LABEL in (body.get("Labels") or {}):
            return self.extension_ok(body, hc, entries)
        return self.sandbox_ok(body, hc)

    def sandbox_ok(self, body: dict, hc: dict) -> str:
        """'' unless this is (or claims to be) a connector sandbox that is not exactly the sandbox."""
        sandbox_net = f"{self.project}_{SANDBOX_NETWORK}"
        endpoints = list(((body.get("NetworkingConfig") or {}).get("EndpointsConfig") or {}))
        labelled = SANDBOX_LABEL in (body.get("Labels") or {})
        if not labelled and str(hc.get("NetworkMode") or "") != sandbox_net and sandbox_net not in endpoints:
            return ""
        if str(hc.get("NetworkMode") or "") != sandbox_net or endpoints not in ([], [sandbox_net]):
            return "a connector sandbox joins cx-sandbox and no other network"
        if not self.connectors_root:
            return "connector sandboxes are not configured (PROXY_CONNECTORS_ROOT)"
        cid = str((body.get("Labels") or {}).get(SANDBOX_LABEL) or "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", cid):
            return "a connector sandbox names its connector"
        if hc.get("ReadonlyRootfs") is not True:
            return "a connector sandbox has a read-only root"
        if body.get("User") != SANDBOX_USER:
            return "a connector sandbox runs as 65534:65534"
        memory = hc.get("Memory")
        if not isinstance(memory, int) or isinstance(memory, bool) or not 0 < memory <= SANDBOX_MEMORY_MAX:
            return "a connector sandbox has at most 256 MB"
        if hc.get("MemorySwap") != memory:
            return "a connector sandbox has no swap"
        cpus = hc.get("NanoCpus")
        if not isinstance(cpus, int) or isinstance(cpus, bool) or not 0 < cpus <= SANDBOX_NANO_CPUS_MAX:
            return "a connector sandbox has at most half a CPU"
        pids = hc.get("PidsLimit")
        if not isinstance(pids, int) or isinstance(pids, bool) or not 0 < pids <= SANDBOX_PIDS_MAX:
            return "a connector sandbox has at most 64 processes"
        if "ALL" not in [str(c).upper() for c in hc.get("CapDrop") or []]:
            return "a connector sandbox drops every capability"
        if hc.get("Mounts") or hc.get("PortBindings") or hc.get("PublishAllPorts") or hc.get("ExtraHosts") \
                or hc.get("Dns") or hc.get("VolumesFrom"):
            return "a connector sandbox has only the binds of its own directory"
        if body.get("Volumes") or body.get("ExposedPorts"):
            return "a connector sandbox has only the binds of its own directory"
        if not tmp_ok(hc.get("Tmpfs")):
            return "a connector sandbox has /tmp, not executable, and no other memory-backed directory"
        for bind in hc.get("Binds") or []:
            parts = str(bind).split(":")
            if len(parts) != 3 or not self.sandbox_bind_ok(cid, parts[0], parts[1], parts[2]):
                return f"a connector sandbox bind that is not its own: {str(bind).split(':')[0][:200]}"
        return ""

    def sandbox_bind_ok(self, cid: str, source: str, target: str, mode: str) -> bool:
        if not source.startswith("/") or ".." in source.split("/"):
            return False
        real = self.realpath(os.path.normpath(source))
        if real in self.engine_paths:
            return mode == "ro" and target.startswith(SANDBOX_ENGINE_TARGET) and ".." not in target
        base = os.path.join(self.connectors_root, cid)
        if os.path.dirname(real) != base:
            return False
        leaf = os.path.basename(real)
        want = SANDBOX_OWN_BINDS.get(leaf)
        if want is None and SANDBOX_MODULE.fullmatch(leaf):
            want = (f"/def/{leaf}", True)
        return want is not None and target == want[0] and mode == ("ro" if want[1] else "rw")

    # -- an extension's containers (§8.1, §8.2) ------------------------------------------
    def _entries(self):
        """registry.json's extensions, read once for the request being decided (None: not configured, or unreadable)."""
        return self.extensions() if self.extensions is not None else None

    def _extension(self, labels, entries) -> tuple[dict | None, str]:
        """(registry entry, '') of the catalog extension a container's label names, else (None, the reason)."""
        if self.extensions is None:
            return None, "extension containers are not configured (PROXY_CONNECTORS_ROOT)"
        if entries is None:
            return None, "an extension container needs the registry (registry.json), which does not read"
        eid = str((labels or {}).get(EXTENSION_LABEL) or "")
        if not EXTENSION_ID.fullmatch(eid):
            return None, "an extension container names its extension"
        entry = next((e for e in entries if isinstance(e, dict) and e.get("id") == eid), None)
        if entry is None or entry.get("place") != "catalog":
            return None, "an extension container is a catalog extension's that the registry lists"
        return entry, ""

    def _allowed_networks(self, entry: dict) -> set[str]:
        nets = {SANDBOX_NETWORK}
        if (entry.get("service") or {}).get("inbound"):
            nets.add(EXTENSION_INBOUND_NETWORK)
        return nets

    def _real(self, path: str) -> str:
        return self.realpath(os.path.normpath(path))

    @staticmethod
    def _under(real: str, base: str) -> bool:
        return real == base or real.startswith(base.rstrip("/") + "/")

    def _store_roots(self, entry: dict) -> list[tuple[str, dict]]:
        """(resolved path, store) of an entry's stores that may be bound: a path that resolves, absolute, and neither
        equal to nor holding a bind root, the connectors' root or the key files (a store that broad is no boundary)."""
        out = []
        broad = [*self.roots, self.connectors_root, self.ext_secrets]
        for s in entry.get("stores") or []:
            path = s.get("path") if isinstance(s, dict) else None
            if not isinstance(path, str) or not path.startswith("/") or ".." in path.split("/"):
                continue
            real = self._real(path)
            if any(b and self._under(self._real(b) if b in self.roots else b, real) for b in broad):
                continue
            out.append((real, s))
        return out

    def _others_hold(self, real: str, mine: str, entry: dict, entries: list, read_only: bool) -> bool:
        """Whether `real` (inside the bound store `mine`) is also inside a store of another extension, other than a
        platform part's tree that holds `mine` whole and an export it reads (read-only)."""
        eid = entry["id"]
        for other in entries:
            if not isinstance(other, dict) or other.get("id") == eid:
                continue
            for s in other.get("stores") or []:
                path = s.get("path") if isinstance(s, dict) else None
                if not isinstance(path, str) or not path.startswith("/"):
                    continue
                theirs = self._real(path)
                if not self._under(real, theirs):
                    continue
                if other.get("place") == "platform" and theirs != mine and self._under(mine, theirs):
                    continue                    # a platform tree around the store (the vault around a vault folder)
                if read_only and self._exported_to(eid, other, s):
                    continue
                return True
        return False

    @staticmethod
    def _exported_to(eid: str, other: dict, store: dict) -> bool:
        """Whether `other` (a catalog or platform extension) exports `store` to the extension `eid`."""
        if other.get("place") not in ("catalog", "platform"):
            return False
        return any(e.get("store") == store.get("name") and eid in [str(r).split(":")[0] for r in e.get("readers") or []]
                   for e in other.get("exports") or [] if isinstance(e, dict))

    def _bind_ok(self, entry: dict, entries: list, source: str, target: str, read_only: bool) -> str:
        """'' when an extension's container may have this bind, else the reason: its own key file at /run/secrets/<KEY>
        (read-only); else a place inside one of its own stores or a store another extension exports to it (read-only),
        and inside no other extension's store, no other extension's connectors directory and no sealed/ directory."""
        if not source.startswith("/") or ".." in source.split("/"):
            return "not its own"
        real = self._real(source)
        eid = entry["id"]
        if self.ext_secrets and self._under(real, self.ext_secrets):
            key = os.path.basename(real)
            ok = read_only and os.path.dirname(real) == os.path.join(self.ext_secrets, f"ext-{eid}") \
                and key in (entry.get("keys") or []) and target == EXTENSION_SECRET_TARGET + key
            return "" if ok else "not its own (a key file of another, or writable)"
        if "sealed" in real.split("/"):
            return "not its own (a sealed directory)"
        if self.connectors_root and self._under(real, self.connectors_root):
            rest = real[len(self.connectors_root):].strip("/").split("/")
            if rest[0] != eid:
                return "not its own (another extension's directory)"
        for mine, _ in self._store_roots(entry):
            if self._under(real, mine):
                return "not its own (inside another extension's store)" \
                    if self._others_hold(real, mine, entry, entries, read_only) else ""
        if read_only:
            for other in entries:
                if not isinstance(other, dict) or other.get("id") == eid:
                    continue
                for theirs, s in self._store_roots(other):
                    if self._under(real, theirs) and self._exported_to(eid, other, s) \
                            and not self._others_hold(real, theirs, other, [e for e in entries if e is not entry], True):
                        return ""
        return "not its own"

    def live_ok(self, body: dict, hc: dict, entries) -> str:
        """§8.2.1: a `live` store (a service's session) is bound into its own extension's containers only."""
        if not entries:
            return ""
        mine = str((body.get("Labels") or {}).get(EXTENSION_LABEL) or "")
        sources = [str(b).split(":")[0] for b in hc.get("Binds") or []]
        sources += [str(m.get("Source") or "") for m in hc.get("Mounts") or [] if m.get("Type") == "bind"]
        for source in sources:
            if not source.startswith("/"):
                continue
            real = self._real(source)
            for e in entries:
                if not isinstance(e, dict) or e.get("id") == mine:
                    continue
                for s in e.get("stores") or []:
                    path = s.get("path") if isinstance(s, dict) else None
                    if s.get("seal") == "live" and isinstance(path, str) and path.startswith("/") \
                            and (self._under(real, self._real(path)) or self._under(self._real(path), real)):
                        return f"a live store of {e.get('id')} is bound only into its own containers: {source[:200]}"
        return ""

    def extension_ok(self, body: dict, hc: dict, entries=None) -> str:
        """'' when a container labelled as an extension's has the extension shape (§8.1), else the reason."""
        labels = body.get("Labels") or {}
        if SANDBOX_LABEL in labels:
            return "a container is a connector sandbox or an extension's, not both"
        entries = self._entries() if entries is None else entries
        entry, why = self._extension(labels, entries)
        if entry is None:
            return why
        service = entry.get("service") or {}
        kind = "service" if (service.get("name") and labels.get(COMPOSE_SERVICE_LABEL) == service["name"]
                             and str(labels.get(COMPOSE_ONEOFF_LABEL) or "").lower() != "true"
                             and self.own(labels)) else "job"
        if hc.get("ReadonlyRootfs") is not True:
            return "an extension container has a read-only root"
        if not tmp_ok(hc.get("Tmpfs")):
            return "an extension container has /tmp, not executable, and no other memory-backed directory"
        if "ALL" not in [str(c).upper() for c in hc.get("CapDrop") or []] or hc.get("CapAdd"):
            return "an extension container drops every capability and adds none"
        if hc.get("GroupAdd"):
            return "an extension container joins no other group"
        if hc.get("PortBindings") or hc.get("PublishAllPorts") or body.get("ExposedPorts"):
            return "an extension container publishes no port"
        # networks: cx-sandbox, and edge only for a service with an inbound path
        allowed = {f"{self.project}_{n}" for n in self._allowed_networks(entry)}
        mode = str(hc.get("NetworkMode") or "")
        endpoints = set((body.get("NetworkingConfig") or {}).get("EndpointsConfig") or {})
        joined = endpoints | ({mode} if mode else set())
        if not joined <= allowed or f"{self.project}_{SANDBOX_NETWORK}" not in joined:
            return "an extension container's networks are cx-sandbox, and edge only for a service with an inbound path"
        # binds: its own stores, exports it reads (read-only), its own key files
        binds = []
        for bind in hc.get("Binds") or []:
            parts = str(bind).split(":")
            opts = parts[2].split(",") if len(parts) > 2 else []
            binds.append((parts[0], parts[1] if len(parts) > 1 else "", "ro" in opts))
        for mount in hc.get("Mounts") or []:
            if mount.get("Type") != "bind":
                return f"an extension container bind that is not its own: {str(mount.get('Source') or '')[:200]}"
            binds.append((str(mount.get("Source") or ""), str(mount.get("Target") or ""), mount.get("ReadOnly") is True))
        if hc.get("VolumesFrom") or body.get("Volumes"):
            return "an extension container has only the binds of its own stores"
        vault_rw = False
        for source, target, read_only in binds:
            if source.endswith("docker.sock") or target.endswith("docker.sock"):
                return "an extension container has no docker socket"
            why = self._bind_ok(entry, entries, source, target, read_only)
            if why:
                return f"an extension container bind that is {why}: {source[:200]}"
            if not read_only:
                real = self._real(source)
                vault_rw = vault_rw or any(str(s.get("at") or "").startswith("vault:") and self._under(real, mine)
                                           for mine, s in self._store_roots(entry))
        users = {SANDBOX_USER} | ({self.puid} if vault_rw and self.puid else set())
        if body.get("User") not in users:
            return ("an extension container runs as 65534:65534, or as the installation's user only when it writes "
                    "a vault store")
        keys = {k for e in entries if isinstance(e, dict) for k in e.get("keys") or [] if isinstance(k, str)}
        for item in body.get("Env") or []:
            if str(item).split("=", 1)[0] in keys:
                return "an extension container has no declared key in its environment (keys are files)"
        memory_max, cpus_max, pids_max, words = EXTENSION_LIMITS[kind]
        memory, cpus, pids = hc.get("Memory"), hc.get("NanoCpus"), hc.get("PidsLimit")
        for value, top in ((memory, memory_max), (cpus, cpus_max), (pids, pids_max)):
            if not isinstance(value, int) or isinstance(value, bool) or not 0 < value <= top:
                return f"an extension's {kind} has at most {words}"
        if kind == "service":
            test = (body.get("Healthcheck") or {}).get("Test") or []
            if not test or str(test[0]).upper() == "NONE":
                return "an extension's service has a healthcheck"
            if (hc.get("RestartPolicy") or {}).get("Name") != "unless-stopped":
                return "an extension's service restarts unless-stopped"
        return ""

    def connect_ok(self, network: str, container: str, labels_of) -> str:
        """'' when this project's container may join this project's network later. Nothing joins cx-sandbox later
        but an extension's container, a connector sandbox joins nothing later, and an extension's container joins
        only the networks its shape allows (told by the network's own name, not its labels)."""
        clabels = labels_of("containers", container) if container else None
        if self.front_door and self.front_door in (network, (labels_of(NETWORK_NAME, network) or {}).get("Name")) \
                and self._network_ok(self.front_door, clabels):
            return ""
        if not self.own(labels_of("networks", network)):
            return "not a network of this project"
        if not self.own(clabels):
            return "not a container of this project"
        name = str((labels_of(NETWORK_NAME, network) or {}).get("Name") or "")
        if SANDBOX_LABEL in clabels:
            return "a connector sandbox joins no network later"
        if EXTENSION_LABEL not in clabels:
            return "nothing joins cx-sandbox later" if name == f"{self.project}_{SANDBOX_NETWORK}" else ""
        entry, why = self._extension(clabels, self._entries())
        if entry is None:
            return why
        if name not in {f"{self.project}_{n}" for n in self._allowed_networks(entry)}:
            return "an extension container's networks are cx-sandbox, and edge only for a service with an inbound path"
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

    def image_delete_ok(self, ref: str, query: dict, images) -> str:
        """'' when the image `ref` may be removed, else the reason. images.inspect(ref) -> {Id, RepoTags} or None;
        images.in_use() -> the ids of the images of every container, running or stopped, or None."""
        if set(query) - {"force", "noprune"} or query.get("force", "") not in FALSE_WORDS:
            return "only a plain remove, never forced"
        if not (OWN_IMAGE_REF.fullmatch(ref) or IMAGE_ID_REF.fullmatch(ref)):
            return f"not an image of {OWN_IMAGE_REPO}"
        if images is None:
            return "images cannot be looked up"
        info = images.inspect(ref)
        if not isinstance(info, dict) or not info.get("Id"):
            return "no such image"
        tags = info.get("RepoTags") or []
        if not tags or any(not OWN_IMAGE_REF.fullmatch(str(t)) for t in tags):
            return f"not an image of {OWN_IMAGE_REPO} only"
        kept = self.kept_images() if self.kept_images else None
        if not kept:
            return "the current gateway image is not known (OPENCLAW_IMAGE in config/instance.env)"
        for name in kept:
            other = images.inspect(name) if (OWN_IMAGE_REF.fullmatch(name) or IMAGE_ID_REF.fullmatch(name)) else None
            if isinstance(other, dict) and other.get("Id") == info["Id"]:
                return "the image the gateway runs or would roll back to"
        used = images.in_use()
        if used is None:
            return "the containers' images cannot be looked up"
        if info["Id"] in used:
            return "an image a container uses"
        return ""

    def name_restore_ok(self, image: str, query: dict, images) -> str:
        """'' when `image` (a full id) may take the name repo:tag back, else the reason: a container of this project
        was made from that name and runs exactly this image, and the name names no image now
        (scripts/image_names.py). Nothing new can run this way, and no name that exists moves."""
        repo, tag = query.get("repo") or "", query.get("tag") or ""
        if set(query) - {"repo", "tag"} or not repo or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
            return "invalid image name"
        if images is None:
            return "images cannot be looked up"
        made = images.made_from(self.project)
        if made is None:
            return "the containers' images cannot be looked up"
        name = f"{repo}:{tag}"
        if image not in made.get(name, set()):
            return "no container of this project was made from that name and runs this image"
        exists = images.exists(name)
        if exists is None:
            return "the name cannot be looked up"
        if exists:
            return "the name names an image already"
        return ""

    # -- the decision -------------------------------------------------------------------
    def decide(self, method: str, path: str, query: dict, body, labels_of, images=None) -> str:
        """'' to allow, else the reason. labels_of(kind, id) -> labels dict or None; images: see image_delete_ok."""
        if method in ("GET", "HEAD"):
            return "export is not allowed" if DENY_READS.search(path) else ""
        own_container = lambda cid: self.own(labels_of("containers", cid))        # noqa: E731
        if method == "POST":
            if path == "/containers/create":
                return self.create_ok(body, labels_of)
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
            if m and FULL_IMAGE_ID.fullmatch(m.group(1)):
                return self.name_restore_ok(m.group(1), query, images)
            if m:
                return tag_ok(m.group(1), query, self.roots[0] if self.roots else "")
            if path == "/networks/create":
                return self.network_ok(body)
            m = re.fullmatch(r"/networks/([^/]+)/(connect|disconnect)", path)
            if m:
                cid = body.get("Container") if isinstance(body, dict) else None
                if m.group(2) == "connect":
                    return self.connect_ok(m.group(1), str(cid or ""), labels_of)
                if not self.own(labels_of("networks", m.group(1))):
                    return "not a network of this project"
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
            m = re.fullmatch(r"/images/(.+)", path)
            if m:
                return self.image_delete_ok(m.group(1), query, images)
        return "not an allowed call"


DIGEST_REF = re.compile(r"^([a-z0-9][a-z0-9._/:-]*)@sha256:[0-9a-f]{64}$")


def stable_tag(root: str, source: str, repo: str, tag: str) -> bool:
    """The first bind root is the checkout. Read its release pins as data on each request
    so an update or rollback immediately changes which digest can take a service's name."""
    service = re.fullmatch(r"ghcr\.io/jagajaga/suslik/([a-z0-9][a-z0-9._-]*)", repo)
    if not root or not service or not source.startswith("ghcr.io/jagajaga/suslik/images@"):
        return False
    try:
        with open(os.path.join(root, "VERSION"), encoding="utf-8") as f:
            version = f.read().strip()
        if not re.fullmatch(r"[0-9][0-9A-Za-z.+_-]*", version) or tag != "v" + version:
            return False
        expected = f"{service[1]} {repo}@{source.split('@')[1]}"
        with open(os.path.join(root, "images.lock"), encoding="utf-8") as f:
            entries = [line.partition("#")[0].strip() for line in f]
        return [line for line in entries if line.split()[:1] == [service[1]]] == [expected]
    except (OSError, ValueError):
        return False


def tag_ok(source: str, query: dict, root: str = "") -> str:
    """A digest can take a tag in its own repository. The only other mapping is pinned
    by both images.lock and VERSION for a service enabled through the apps."""
    m = DIGEST_REF.fullmatch(source)
    if not m:
        return "only an image pulled by digest can be tagged"
    repo, tag = query.get("repo") or "", query.get("tag") or ""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
        return "invalid image tag"
    if repo != m.group(1) and not stable_tag(root, source, repo, tag):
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
    path = path.rstrip("/") or "/"
    tagging = path.startswith("/images/") and path.endswith("/tag")
    query = urllib.parse.parse_qs(qs, keep_blank_values=tagging)
    if tagging and any(len(query.get(k, [])) != 1 for k in ("repo", "tag")):
        return None  # the proxy and daemon must see the same destination
    return path, {k: v[-1] for k, v in query.items()}


# ----------------------------------------------------------------------------- transport

IDLE_S = 3600.0     # a call that says nothing for this long is dropped


def idle_limit(path: str, upgrade: bool) -> float | None:
    """How long a relayed call may stay silent. A container's wait and attach say nothing until it ends or
    prints, and a job runs for hours (the daily Telegram backup: 3 h and more, its output in its own log), so
    they have no limit: they end when the container does or the client goes away. Everything else: IDLE_S."""
    if upgrade or re.fullmatch(r"/(v[0-9.]+/)?containers/[^/]+/(wait|attach)", path):
        return None
    return IDLE_S

def _upstream() -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(UPSTREAM)
    return s


def labels_of(kind: str, ident: str):
    """Labels of a container or network, asked from the daemon itself; for NETWORK_NAME, {"Name": the network's name}."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", ident):
        return None
    want_name = kind == NETWORK_NAME
    kind = "networks" if want_name else kind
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
    if want_name:
        return {"Name": info.get("Name")}
    return (info.get("Config") or {}).get("Labels") if kind == "containers" else info.get("Labels")


def _get_json(path: str):
    """GET `path` from the daemon itself: the parsed JSON of a 200 answer, else None."""
    s = _upstream()
    try:
        s.sendall(f"GET {path} HTTP/1.0\r\nHost: docker\r\n\r\n".encode())
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    finally:
        s.close()
    head, _, payload = data.partition(b"\r\n\r\n")
    if b" 200 " not in head.split(b"\r\n", 1)[0]:
        return None
    try:
        return json.loads(payload)
    except ValueError:
        return None


def _status(path: str):
    """The status code of GET `path` from the daemon itself, None when it cannot be read."""
    s = _upstream()
    try:
        s.sendall(f"GET {path} HTTP/1.0\r\nHost: docker\r\n\r\n".encode())
        head = b""
        while b"\r\n" not in head and (chunk := s.recv(4096)):
            head += chunk
    finally:
        s.close()
    m = re.match(rb"HTTP/\d\.\d (\d{3})", head)
    return int(m.group(1)) if m else None


class DaemonImages:
    """What Policy.image_delete_ok and Policy.name_restore_ok ask of the daemon."""

    @staticmethod
    def inspect(ref: str):
        if not (OWN_IMAGE_REF.fullmatch(ref) or IMAGE_ID_REF.fullmatch(ref)):
            return None
        info = _get_json(f"/images/{ref}/json")
        return info if isinstance(info, dict) else None

    @staticmethod
    def made_from(project: str):
        """{name: {image ids}}: the name each of the project's containers was made from and the image it runs."""
        filters = urllib.parse.quote(json.dumps({"label": [f"{PROJECT_LABEL}={project}"]}))
        listed = _get_json(f"/containers/json?all=1&filters={filters}")
        if not isinstance(listed, list):
            return None
        made: dict[str, set] = {}
        for c in listed:
            cid = str(c.get("Id") or "") if isinstance(c, dict) else ""
            if not re.fullmatch(r"[0-9a-f]{12,64}", cid):
                continue
            info = _get_json(f"/containers/{cid}/json")
            config = info.get("Config") or {} if isinstance(info, dict) else {}
            if (config.get("Labels") or {}).get(PROJECT_LABEL) != project:
                continue
            made.setdefault(str(config.get("Image") or ""), set()).add(str(info.get("Image") or ""))
        return made

    @staticmethod
    def exists(name: str):
        """True/False whether the name names an image; None when the daemon cannot say."""
        if not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", name):
            return None
        status = _status(f"/images/{name}/json")
        return {200: True, 404: False}.get(status)

    @staticmethod
    def in_use():
        listed = _get_json("/containers/json?all=1")
        if not isinstance(listed, list):
            return None
        return {str(c.get("ImageID") or "") for c in listed if isinstance(c, dict)}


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
            reason = self.policy.decide(method.upper(), path, query, body, labels_of, DaemonImages)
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
            self._relay(client, up, two_way=upgrade, idle=idle_limit(path, upgrade))
        except OSError:
            pass
        finally:
            up.close()

    @staticmethod
    def _relay(client: socket.socket, up: socket.socket, two_way: bool, idle: float | None = IDLE_S) -> None:
        open_ends = {client, up}
        while up in open_ends:
            ready, _, _ = select.select(list(open_ends), [], [], idle)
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
    engine = [p for p in os.environ.get("PROXY_ENGINE_PATHS", "").split(":") if p]
    connectors_root = os.environ.get("PROXY_CONNECTORS_ROOT", "")
    # the extensions' stores: registry.json beside the connectors (PROXY_REGISTRY to name another file)
    registry = os.environ.get("PROXY_REGISTRY") or (os.path.join(connectors_root, "registry.json") if connectors_root else "")
    Handler.policy = Policy(project, roots, subnets=subnets, engine_paths=engine, connectors_root=connectors_root,
                            extensions=registry_extensions(registry) if registry else None,
                            puid=f"{os.getuid()}:{os.getgid()}",
                            ext_secrets=os.environ.get("PROXY_EXTENSION_SECRETS", ""),
                            front_door=os.environ.get("PROXY_FRONT_DOOR", ""),
                            kept_images=kept_images(os.environ["PROXY_INSTANCE_ENV"])
                            if os.environ.get("PROXY_INSTANCE_ENV") else None)
    port = int(os.environ.get("PROXY_PORT", "2375"))
    with Server(("0.0.0.0", port), Handler) as server:
        print(f"docker-proxy: project {project}, {len(roots)} bind root(s), {len(subnets)} subnet(s), port {port}", flush=True)
        server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
