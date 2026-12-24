#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's own modules (docs/modules/owner-modules.md): modules the owner installs for himself, which Suslik
neither ships, builds nor publishes. Each is a folder DATA_DIR/modules/<id>/ with a module.json
(connectors/module.schema.json) beside whatever it is built from and keeps. OWNER_MODULES in config/instance.env
lists the ones that are on.

    owner_modules.py fragment          check the modules that are on; write the compose file and the proxy routes of
                                       those accepted (STATE_DIR/owner-modules/); print `file PATH` and one
                                       `profile owner-<id>` per module, for scripts/stack. Refusals go to stderr.
    owner_modules.py check FOLDER      check one module's folder (before switching it on); exit 1 when refused
    owner_modules.py job ID JOB        run one of a module's jobs (the scheduler does, see jobs())
    owner_modules.py openclaw          the assistant's MCP server entries of the modules that are on, as JSON

What a module gets is decided here, not by its definition (docs/SECURITY.md "The owner's own modules"):

  * its containers are services of the stack, under the profile owner-<id>, with the stack's hardening: no new
    privileges, every capability dropped, a memory and process limit, no published port;
  * they mount only files and directories inside the module's folder, checked after symlinks are resolved;
    privileged mode, host networking, devices, host namespaces, the docker socket or any other host path cannot be
    said at all, and the definition is refused when it tries (the schema's x-refused fields);
  * they sit on the stack's `modules` network (internal: no route out), joined by connectors-proxy alone, where each
    answers to <name>.modules; `egress` adds the stack's outbound network, `exitNode` the internal `exit` network,
    where the tailnet module's proxy is the only way out;
  * its containers run with an init process, and are watched by the scheduler's liveness job (scripts/liveness.py):
    the MCP container must list its tools in time, or it is restarted (the scheduler joins `modules` for that);
  * an MCP server is reached by the assistant only through connectors-proxy, which adds the module's key from a file
    of its folder; the assistant's entry carries no credential;
  * the images are built on the owner's machine from his folder and named localhost/suslik-owner/<service>:local,
    which no registry serves and no release lists (images.lock, the image build: tests/test_owner_modules.py).

Jobs are run by the scheduler, each in a new container of one of the module's own (its image, mounts and
networks), never in the scheduler itself. Stdlib only.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
from typing import Callable, NamedTuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.append(ROOT)                    # appended: the repository never shadows the stdlib
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
sys.path.insert(1, os.path.join(ROOT, "scripts"))
import instance_settings as settings  # noqa: E402

from connectors.engine import definition  # noqa: E402

SCHEMA_PATH = os.path.join(ROOT, "connectors", "module.schema.json")
DEFINITION = "module.json"
MAX_DEFINITION = 64 * 1024
ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,23}$")
PROFILE = "owner-"                           # a module's compose profile: owner-<id>
MODULE = "owner:"                            # a module's jobs' `module` in scripts/jobs.py
JOB = "owner-"                               # a module's job's name: owner-<id>-<job>
LABEL = "suslik.owner-module"
VERSION_LABEL, DOCTOR_LABEL, TEST_LABEL = "suslik.module-version", "suslik.doctor", "suslik.test"
IMAGE = "localhost/suslik-owner/{}:local"    # localhost: a pull of it can never reach a public registry
# On every module image built here, as on the stack's own (stack/compose.yml x-image-labels): a host's nightly
# `docker image prune -a --filter "label!=..."` skips it. Without it the prune untags :local of an image a container
# still uses whenever that image has a second tag (it removes the references one by one and only the last is refused),
# and the next `stack up --no-build` fails with "No such image".
KEEP_LABEL = "me.jagajaga.suslik.keep"
NETWORK, EGRESS, EXIT = "modules", "egress", "exit"
# The name a module's container answers to on `modules` alone. Its plain name is ambiguous for a container that is on
# egress too (connectors-proxy, a job of an egress module): Docker may answer with the egress address, where
# containers cannot reach each other.
ALIAS = "{}." + NETWORK
PROXY = "connectors-proxy"
PROXY_URL = f"http://{PROXY}:8000"
SCHEDULER = "scheduler"
TAILNET, EXIT_PROXY = "tailnet", "ts-openclaw"      # the installer's module, and its service: the proxy on `exit`
PROXY_ROUTES = "/run/modules"                # the route files, one per module with an MCP server
PROXY_KEYS = "/run/module-keys"              # the key file of each, one per module
MEMORY, PIDS, STOP_GRACE = "1g", 512, "30s"
JOB_TIMEOUT_S = 30 * 60
NOTIFY_PREFIX = "notify: "
NOTIFY_MAX = 400

with open(SCHEMA_PATH, encoding="utf-8") as _f:
    SCHEMA = json.load(_f)


class Module(NamedTuple):
    id: str
    folder: str               # the folder, symlinks resolved
    d: dict                   # its definition, checked


# ----------------------------------------------------------------------------- where they are

def modules_dir(get=settings.get) -> str | None:
    """DATA_DIR/modules: the owner's data, so the backup of a standard install holds it, the docker proxy lets a
    job bind it, and the assistant (which never mounts DATA_DIR) cannot read it. None without a DATA_DIR."""
    data = get("DATA_DIR")
    return os.path.join(data, "modules") if data else None


def state_dir(get=settings.get) -> str:
    """STATE_DIR/owner-modules: what this script writes (the compose file and the proxy's routes)."""
    state = get("STATE_DIR") or os.path.join(ROOT, "state")
    return os.path.join(state if os.path.isabs(state) else os.path.join(ROOT, state), "owner-modules")


def stack_services(root: str = ROOT) -> frozenset[str]:
    """The services of stack/compose.yml: a module's container never takes one of their names (compose would merge
    it into that service)."""
    import pins
    return frozenset(pins.compose_services(root))


# ----------------------------------------------------------------------------- checking a definition

def _duration_s(text: str) -> int:
    import jobs as manifest
    return manifest.parse_span(text)


def _inside(folder: str, rel: str) -> str | None:
    """The path `rel` of the module's folder, symlinks resolved, when it is inside the folder; else None."""
    if definition._climbs(rel):
        return None
    real = os.path.realpath(os.path.join(folder, rel))
    return real if real.startswith(folder.rstrip("/") + "/") else None


def _context(folder: str, rel: str) -> str | None:
    """A build context: the folder itself (.) or a directory inside it."""
    rel = rel.rstrip("/")
    return folder if rel == "." else _inside(folder, rel)


def _kind(path: str) -> str | None:
    """file or dir for a regular file or directory; None for anything else (a socket, a device) or nothing."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return None
    return "dir" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else None


def _from_lines(dockerfile: str) -> list[str]:
    """The image each FROM of a Dockerfile names (a stage name it refers back to is left out)."""
    stages: set[str] = set()
    out = []
    with open(dockerfile, encoding="utf-8") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2 and parts[0].upper() == "FROM":
                args = [p for p in parts[1:] if not p.startswith("--")]
                if args and args[0].lower() not in stages:
                    out.append(args[0])
                if len(args) >= 3 and args[1].upper() == "AS":
                    stages.add(args[2].lower())
    return out


def _check_mounts(folder: str, mounts: list, where: str, out: list[str], targets: set[str]) -> None:
    for i, m in enumerate(mounts):
        here = f"{where}[{i}]"
        real = _inside(folder, m["source"])
        if real is None:
            out.append(f"{here}.source must be a path inside the module's folder (it is {json.dumps(m['source'])}).")
        elif _kind(real) is None:
            out.append(f"{here}.source must be an existing file or directory of the module's folder.")
        if m["target"] in targets:
            out.append(f"{here}.target {m['target']} is mounted twice.")
        targets.add(m["target"])


def _rules(d: dict, folder: str, name: str, taken: frozenset[str], walker, out: list[str]) -> None:
    mid = d["id"]
    if mid != name:
        out.append(f"id must be the folder's name ({name}), not {mid}.")
    for path, value in walker.paths:
        if definition._climbs(value):
            out.append(f"{path} must not climb out of the module's folder with . or ..")
    for path, value in walker.regexes:
        definition._check_pattern(value, path, out)
    refused = {k: v["x-refused"] for k, v in SCHEMA["$defs"]["container"]["properties"].items() if "x-refused" in v}
    names: list[str] = []
    for i, c in enumerate(d["containers"]):
        here = f"containers[{i}]"
        for key in c:
            if key in refused:
                out.append(f"{here}.{key} is refused: {refused[key]}.")
        n = c["name"]
        if n != mid and not n.startswith(mid + "-"):
            out.append(f"{here}.name must be {mid} or start with {mid}- (it is {n}).")
        if n in taken:
            out.append(f"{here}.name {n} is a service of the stack itself.")
        if n in names:
            out.append(f"{here}.name {n} is used twice.")
        names.append(n)
        if ("build" in c) == ("image" in c):
            out.append(f"{here} says exactly one of build (made from the module's folder) and image (pinned by digest).")
        if c.get("egress") and c.get("exitNode"):
            out.append(f"{here} says egress and exitNode: with egress it could leave without the exit node. Say one.")
        build = c.get("build")
        if build:
            ctx = _context(folder, build["context"])
            if ctx is None or _kind(ctx) != "dir":
                out.append(f"{here}.build.context must be a directory of the module's folder.")
            else:
                df = os.path.realpath(os.path.join(ctx, build.get("dockerfile", "Dockerfile")))
                if not df.startswith(folder.rstrip("/") + "/") or _kind(df) != "file":
                    out.append(f"{here}.build.dockerfile must be a file of the module's folder.")
                elif build.get("from") and any(ref != build["from"] for ref in _from_lines(df) or [""]):
                    out.append(f"{here}.build.from: every FROM of its Dockerfile must be {build['from']}.")
        _check_mounts(folder, c.get("mounts") or [], f"{here}.mounts", out, set())
    mcp = d.get("mcp")
    if mcp:
        if mcp["container"] not in names:
            out.append(f"mcp.container names '{mcp['container']}', which is not one of the module's containers.")
        if "bearer" in mcp:
            key = _inside(folder, mcp["bearer"])
            if key is None or _kind(key) != "file":
                out.append("mcp.bearer must be a file of the module's folder.")
            elif os.stat(key).st_mode & 0o077:
                out.append(f"mcp.bearer: {mcp['bearer']} must be readable by its owner only (chmod 600).")
    live = d.get("liveness") or {}
    if live.get("probe") == "mcp" and not mcp:
        out.append("liveness.probe mcp needs an mcp server.")
    if "timeout" in live and not 1 <= _duration_s(live["timeout"]) <= 120:
        out.append("liveness.timeout must be between 1s and 2m.")
    if ("tool" in live or "args" in live or "every" in live) and \
            not (mcp and live.get("probe", "mcp") == "mcp" and "tool" in live):
        out.append("liveness.tool, args and every need the mcp probe, an mcp server and a tool.")
    if "every" in live and not 120 <= _duration_s(live["every"]) <= 86400:
        out.append("liveness.every must be between 2m and 1d.")
    jobs: list[str] = []
    for i, j in enumerate(d.get("jobs") or []):
        here = f"jobs[{i}]"
        if j["id"] in jobs:
            out.append(f"{here}.id {j['id']} is used twice.")
        jobs.append(j["id"])
        if j["container"] not in names:
            out.append(f"{here}.container names '{j['container']}', which is not one of the module's containers.")
        if ("every" in j) == ("cron" in j):
            out.append(f"{here} says exactly one of every and cron.")
        if "every" in j and _duration_s(j["every"]) < 60:
            out.append(f"{here}.every must be at least 1m.")
        if (j.get("onlyIf") or {}).get("logs") and "every" not in j:
            out.append(f"{here}.onlyIf.logs needs every (the logs read are those since the last run).")
        if j.get("onlyIf") == {}:
            out.append(f"{here}.onlyIf must say file or logs.")
        if re.search(r"\s", j["run"][0]):
            out.append(f"{here}.run[0] is the program: one word, without spaces.")
        if "timeout" in j and not 60 <= _duration_s(j["timeout"]) <= 6 * 3600:
            out.append(f"{here}.timeout must be between 1m and 6h.")
        own = next((c for c in d["containers"] if c["name"] == j["container"]), {})
        _check_mounts(folder, j.get("mounts") or [], f"{here}.mounts", out, {m["target"] for m in own.get("mounts") or []})
        cond = (j.get("onlyIf") or {}).get("file")
        if cond and _inside(folder, cond) is None:
            out.append(f"{here}.onlyIf.file must be a path inside the module's folder.")


def load(folder: str, taken: frozenset[str] | None = None, parent: str | None = None) -> Module:
    """The module in `folder`, checked against the schema and its folder; raises definition.Invalid with every reason.
    `parent`: the modules' directory it must sit in, as itself and not as a link to somewhere else."""
    name = os.path.basename(os.path.normpath(folder))
    real = os.path.realpath(folder)
    if parent is not None and real != os.path.join(os.path.realpath(parent), name):
        raise definition.Invalid([f"{name} must be a folder of {parent}, not a link to another place."])
    if not ID_RE.match(name):
        raise definition.Invalid([f"{name}: a module's folder is named by its id (2 to 24 lowercase letters, digits "
                                  "or hyphens, starting with a letter)."])
    try:
        fd = os.open(os.path.join(real, DEFINITION), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as f:
            text = f.read(MAX_DEFINITION + 1)
    except OSError as e:
        raise definition.Invalid([f"{name}/{DEFINITION} cannot be read ({e.__class__.__name__})."]) from None
    if len(text) > MAX_DEFINITION:
        raise definition.Invalid([f"{name}/{DEFINITION} is longer than {MAX_DEFINITION} bytes."])
    try:
        d = definition._parse(text)
    except ValueError as e:
        raise definition.Invalid([f"{name}/{DEFINITION} is not valid JSON ({e})."]) from None
    walker = definition._Walker(SCHEMA)
    out: list[str] = []
    walker.check(walker.root, d, "", out)
    out = [r.replace("a connector definition has", "a module definition has") for r in out]
    if not out:
        _rules(d, real, name, stack_services() if taken is None else taken, walker, out)
    if out:
        raise definition.Invalid(list(dict.fromkeys(out)))
    return Module(d["id"], real, d)


def _uses_exit(m: Module) -> bool:
    return any(c.get("exitNode") for c in m.d["containers"])


def enabled(get=settings.get, get_list=settings.get_list, taken: frozenset[str] | None = None) \
        -> tuple[list[Module], list[str]]:
    """The modules OWNER_MODULES switches on that are accepted, and one line for each refused (why)."""
    base = modules_dir(get)
    mods: list[Module] = []
    refused: list[str] = []
    seen: set[str] = set()
    for mid in get_list("OWNER_MODULES"):
        if mid in seen:
            continue
        seen.add(mid)
        if base is None:
            refused.append(f"{mid}: DATA_DIR is not set, so there is no modules folder")
            continue
        if not ID_RE.match(mid):
            refused.append(f"{mid[:40]!r} is not a module id")
            continue
        try:
            m = load(os.path.join(base, mid), taken, parent=base)
        except definition.Invalid as e:
            refused.append(f"{mid} is refused: {'; '.join(e.reasons)[:600]}")
            continue
        if _uses_exit(m) and TAILNET not in get_list("MODULES"):
            refused.append(f"{mid} is refused: it goes out through your exit node, which needs the {TAILNET} module")
            continue
        mods.append(m)
    names: dict[str, str] = {}
    kept = []
    for m in mods:
        clash = [c["name"] for c in m.d["containers"] if c["name"] in names]
        if clash:
            refused.append(f"{m.id} is refused: {clash[0]} is a container of {names[clash[0]]} already")
            continue
        names.update({c["name"]: m.id for c in m.d["containers"]})
        kept.append(m)
    return kept, refused


def _said(folder: str) -> dict:
    """The title and blurb a definition gives, read without checking it (for a module that is refused or off)."""
    try:
        fd = os.open(os.path.join(folder, DEFINITION), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as f:
            d = json.loads(f.read(MAX_DEFINITION + 1))
    except (OSError, ValueError):
        return {}
    return {k: d[k] for k in ("title", "blurb") if isinstance(d, dict) and isinstance(d.get(k), str) and d[k].strip()}


def installed(get=settings.get, get_list=settings.get_list, taken: frozenset[str] | None = None) -> list[dict]:
    """Every module the owner has: each folder of DATA_DIR/modules with a module.json, then each id OWNER_MODULES
    names without one, in that order, for the apps' list (connectors_registry.Registry.owner_entries). Per module:
    {id, title, blurb, wanted (OWNER_MODULES names it), accepted (it is on: wanted and its definition accepted),
    why (the reasons it is refused, else ""), containers, jobs ([{id, stop}]), state (its state/ folder, or None)}.
    Off modules are checked too, so a definition he is about to switch on says now whether it would be refused."""
    base = modules_dir(get)
    wanted = [m for m in dict.fromkeys(get_list("OWNER_MODULES")) if ID_RE.match(m)]
    names = []
    if base is not None:
        with contextlib.suppress(OSError):
            names = sorted(n for n in os.listdir(base) if ID_RE.match(n) and os.path.isfile(os.path.join(base, n, DEFINITION)))
    on = {m.id for m in enabled(get, get_list, taken)[0]} if wanted else set()
    out = []
    for mid in names + [m for m in wanted if m not in names]:
        folder = os.path.join(base, mid) if base is not None else None
        row = {"id": mid, "title": mid, "blurb": "", "wanted": mid in wanted, "accepted": mid in on, "why": "",
               "containers": [], "jobs": [], "state": None}
        if folder is None or mid not in names:
            row["why"] = "it is not in your modules folder"
            out.append(row)
            continue
        row.update(_said(folder))
        try:
            m = load(folder, taken, parent=base)
        except definition.Invalid as e:
            row["why"] = "; ".join(e.reasons)
        else:
            row.update(title=m.d["title"], blurb=m.d["blurb"], containers=[c["name"] for c in m.d["containers"]],
                       jobs=[{"id": j["id"], "stop": bool(j.get("stop"))} for j in m.d.get("jobs") or []],
                       state=os.path.join(m.folder, "state"))
            if mid in wanted and mid not in on:
                row["why"] = "a part of it has the same name as a part of another module"
        out.append(row)
    return out


# ----------------------------------------------------------------------------- what the stack gets

def _volumes(folder: str, mounts: list) -> list[dict]:
    return [{"type": "bind", "source": _inside(folder, m["source"]), "target": m["target"],
             "read_only": bool(m.get("readOnly")), "bind": {"create_host_path": False}} for m in mounts]


def _literal(text: str) -> str:
    """A value compose passes on as written: it would read ${...} in it as a setting of the instance."""
    return text.replace("$", "$$")


def service(m: Module, c: dict) -> dict:
    """One container of a module as a compose service, with the stack's hardening whatever the definition says."""
    # init: a process the server leaves behind (a browser's children) is reaped instead of piling up until the
    # process limit; the limits make a leak end in a restart (scripts/liveness.py) rather than grow for days.
    svc: dict = {"profiles": [PROFILE + m.id], "labels": {LABEL: m.id}, "restart": "unless-stopped", "init": True,
                 "security_opt": ["no-new-privileges:true"], "cap_drop": ["ALL"],
                 "mem_limit": c.get("memory", MEMORY), "pids_limit": c.get("pids", PIDS),
                 "stop_grace_period": STOP_GRACE,
                 "networks": {NETWORK: {"aliases": [ALIAS.format(c["name"])]}, **({EGRESS: {}} if c.get("egress") else {}),
                              **({EXIT: {}} if c.get("exitNode") else {})}}
    if "build" in c:
        svc["build"] = {"context": _context(m.folder, c["build"]["context"]),
                        "dockerfile": c["build"].get("dockerfile", "Dockerfile"), "labels": {KEEP_LABEL: "true"}}
        svc["image"] = IMAGE.format(c["name"])
        svc["pull_policy"] = "never"           # built here, never pulled: no registry has it
    else:
        svc["image"] = c["image"]
        svc["pull_policy"] = "missing"
    if c.get("user"):
        svc["user"] = c["user"]
    if c.get("shm"):
        svc["shm_size"] = c["shm"]
    if c.get("readOnly"):
        svc["read_only"] = True
        svc["tmpfs"] = ["/tmp:size=64m"]
    if c.get("command"):
        svc["command"] = [_literal(x) for x in c["command"]]
    if c.get("environment"):
        svc["environment"] = {k: _literal(v) for k, v in c["environment"].items()}
    if c.get("mounts"):
        svc["volumes"] = _volumes(m.folder, c["mounts"])
    # what self-admin's module doctor (selfadmin/modcare.py) reads without the module's folder: its version and its
    # own self-check and tests, run only by the doctor (docker exec, or a sandboxed candidate)
    svc["labels"][VERSION_LABEL] = str(m.d["version"])
    for key, label in (("doctor", DOCTOR_LABEL), ("test", TEST_LABEL)):
        if c.get(key):
            svc["labels"][label] = _literal(json.dumps(c[key]))
    if c.get("healthcheck"):
        svc["healthcheck"] = {"test": ["CMD", *map(_literal, c["healthcheck"])], "interval": "60s", "timeout": "10s", "retries": 3,
                              "start_period": "60s"}
    return svc


def route(m: Module) -> str:
    """The connectors proxy's route of a module's MCP server (stack/connectors/proxy.Caddyfile, owner_module)."""
    mcp = m.d["mcp"]
    snippet = "owner_module" if mcp.get("bearer") else "owner_module_open"
    dial, host = f"{ALIAS.format(mcp['container'])}:{mcp['port']}", f"{mcp['container']}:{mcp['port']}"
    return f"import {snippet} {m.id} {dial} {host} {mcp['path']}\n"


def fragment(mods: list[Module], routes_dir: str) -> dict:
    """The compose file of the modules that are on: their services, and connectors-proxy joined to `modules` with the
    routes and keys of those with an MCP server. The modules network itself is stack/compose.yml's."""
    services = {c["name"]: service(m, c) for m in mods for c in m.d["containers"]}
    served = [m for m in mods if m.d.get("mcp")]
    if served:
        digest = hashlib.sha256("".join(route(m) for m in served).encode()).hexdigest()[:16]
        keys = [{"type": "bind", "source": _inside(m.folder, m.d["mcp"]["bearer"]),
                 "target": f"{PROXY_KEYS}/{m.id}", "read_only": True, "bind": {"create_host_path": False}}
                for m in served if m.d["mcp"].get("bearer")]
        services[PROXY] = {
            # a changed route changes the label, so `up` recreates the proxy and it reads the routes again
            "labels": {"suslik.owner-routes": digest},
            "networks": {NETWORK: {}},
            "volumes": [{"type": "bind", "source": routes_dir, "target": PROXY_ROUTES, "read_only": True}] + keys}
        # the scheduler's liveness job asks each MCP server for its tools (scripts/liveness.py); it listens on nothing
        services[SCHEDULER] = {"networks": {NETWORK: {}}}
    if any(_uses_exit(m) for m in mods):
        services[EXIT_PROXY] = {"networks": {EXIT: {}}}
    return {"services": services}


def openclaw(mods: list[Module]) -> dict:
    """{server: entry} the assistant gets for the modules with an MCP server: the proxy's address, no credential, and
    the tools the module hides from it (`mcp.hideTools`, OpenClaw's toolFilter.exclude: the assistant never sees them)."""
    out = {}
    for m in mods:
        mcp = m.d.get("mcp")
        if mcp:
            entry = {"url": f"{PROXY_URL}/m/{m.id}/mcp", "transport": "streamable-http", "enabled": True,
                     "requestTimeoutMs": _duration_s(mcp.get("timeout", "60s")) * 1000}
            if mcp.get("hideTools"):
                entry["toolFilter"] = {"exclude": list(mcp["hideTools"])}
            out[mcp.get("server", m.id)] = entry
    return out


def _write(path: str, text: str) -> None:
    """Write `text` to `path` when it differs, atomically (scripts/stack runs on the host and in the scheduler)."""
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return
    except OSError:
        pass
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def write(mods: list[Module], out_dir: str) -> str:
    """Write the compose file and the routes under `out_dir`; returns the compose file's path. Routes of modules that
    are no longer on are removed."""
    routes = os.path.join(out_dir, "routes")
    os.makedirs(routes, mode=0o755, exist_ok=True)
    want = {f"{m.id}.caddy": route(m) for m in mods if m.d.get("mcp")}
    for name in os.listdir(routes):
        if name.endswith(".caddy") and name not in want:
            os.remove(os.path.join(routes, name))
    for name, text in want.items():
        _write(os.path.join(routes, name), text)
    path = os.path.join(out_dir, "compose.json")
    head = {"x-written-by": "scripts/owner_modules.py from DATA_DIR/modules/*/module.json; changes here are lost"}
    _write(path, json.dumps({**head, **fragment(mods, routes)}, indent=2, sort_keys=False) + "\n")
    return path


# ----------------------------------------------------------------------------- jobs

def jobs(mods: list[Module], taken: frozenset[str] = frozenset()) -> tuple[dict, list[str]]:
    """{name: jobs.Job} of the modules that are on, run by the scheduler as `owner_modules.py job <id> <job>`; and a
    line for each job left out because the manifest has its name."""
    import jobs as manifest
    out: dict = {}
    refused: list[str] = []
    for m in mods:
        for j in m.d.get("jobs") or []:
            name = f"{JOB}{m.id}-{j['id']}"
            if name in taken:
                refused.append(f"{name} is left out: config/jobs.toml has a job of that name")
                continue
            raw = {"module": MODULE + m.id, "run": [shlex.join(["python3", "scripts/owner_modules.py", "job", m.id, j["id"]])],
                   "timeout": j.get("timeout", f"{JOB_TIMEOUT_S // 60}m"), "on_failure": j.get("on_failure", "health")}
            if "every" in j:
                raw["every"] = j["every"]
            else:
                raw["cron"] = list(j["cron"])
            out[name] = manifest._job(name, raw)
    return out, refused


Call = Callable[..., tuple[int, str]]


def _call(argv: list[str], timeout: float | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return 124, out
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _notify(text: str) -> None:
    subprocess.run([os.path.join(ROOT, "scripts", "notify-telegram.sh"), text], timeout=60, check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _held(m: Module, job: dict, stack: str, call: Call) -> str | None:
    """Why a job with onlyIf runs now (None: it does not)."""
    cond = job.get("onlyIf") or {}
    if cond.get("file"):
        path = _inside(m.folder, cond["file"])
        if path and os.path.isfile(path):
            return f"{cond['file']} is there"
    if cond.get("logs"):
        since = f"{_duration_s(job['every']) + 60}s"
        rc, text = call([stack, "logs", "--no-log-prefix", "--since", since, job["container"]], timeout=120)
        if rc == 0 and re.search(cond["logs"], text, re.M):
            return f"its container printed a line matching onlyIf.logs in the last {since}"
    return None


def run_job(m: Module, jid: str, *, stack: str | None = None, call: Call = _call,
            notify: Callable[[str], None] = _notify, project: str | None = None) -> int:
    """Run job `jid` of module `m`: in a new container of the job's container (`stack run`, the service's image,
    mounts and networks, plus the job's own mounts), with the service stopped around it when the job says stop. A
    line `notify: <text>` the job prints is sent to the owner (the last one, once). The exit code is the job's."""
    job = next((j for j in m.d.get("jobs") or [] if j["id"] == jid), None)
    if job is None:
        print(f"owner-modules: {m.id} has no job {jid}", file=sys.stderr)
        return 2
    stack = stack or os.path.join(ROOT, "scripts", "stack")
    if job.get("onlyIf"):
        why = _held(m, job, stack, call)
        if why is None:
            print(f"owner-modules: {m.id}/{jid}: nothing to do (onlyIf holds no condition)")
            return 0
        print(f"owner-modules: {m.id}/{jid}: runs because {why}")
    svc = job["container"]
    budget = max(60, _duration_s(job.get("timeout", f"{JOB_TIMEOUT_S}s")) - 60)  # inside the scheduler's own limit
    name = f"{project or settings.get('COMPOSE_PROJECT_NAME') or 'suslik'}-{svc}-job-{jid}"
    argv = [stack, "run", "--rm", "--no-deps", "-T", "--name", name]
    for mount in job.get("mounts") or []:
        argv += ["-v", f"{_inside(m.folder, mount['source'])}:{mount['target']}" + (":ro" if mount.get("readOnly") else "")]
    argv += ["--entrypoint", job["run"][0], svc, *job["run"][1:]]
    stopped = False

    def stop_here(signum, frame):            # the scheduler's timeout: clean up below, then go
        raise SystemExit(128 + signum)
    previous = signal.signal(signal.SIGTERM, stop_here)
    rc, text = 1, ""
    try:
        if job.get("stop"):
            rc, text = call([stack, "stop", "-t", "30", svc], timeout=120)
            if rc != 0:
                print(f"owner-modules: {m.id}/{jid}: {svc} did not stop (exit {rc}); the job is not run\n{text[-2000:]}")
                return rc
            stopped = True
        rc, text = call(argv, timeout=budget)
        print(text[-20000:], end="" if text.endswith("\n") else "\n")
        if rc == 124:
            print(f"owner-modules: {m.id}/{jid}: still running after {budget} s; stopped")
    finally:
        call(["docker", "rm", "-f", name], timeout=60)      # a run left behind by a timeout; none otherwise
        if stopped:
            start_rc, out = call([stack, "start", svc], timeout=180)
            if start_rc != 0:
                print(f"owner-modules: {m.id}/{jid}: {svc} did not start again (exit {start_rc})\n{out[-2000:]}")
                rc = rc or start_rc
        signal.signal(signal.SIGTERM, previous)
    said = [ln[len(NOTIFY_PREFIX):] for ln in text.splitlines() if ln.startswith(NOTIFY_PREFIX)]
    if said:
        clean = "".join(ch for ch in said[-1] if ch.isprintable())[:NOTIFY_MAX].strip()
        if clean:
            notify(f"{m.d['title']}: {clean}")
    return rc


# ----------------------------------------------------------------------------- the command line

def main(argv: list[str]) -> int:
    if argv == ["fragment"]:
        mods, refused = enabled()
        for line in refused:
            print(f"owner-modules: {line}", file=sys.stderr)
        if not mods:
            return 0
        print(f"file {write(mods, state_dir())}")
        for m in mods:
            print(f"profile {PROFILE}{m.id}")
        return 0
    if len(argv) == 2 and argv[0] == "check":
        try:
            m = load(argv[1])
        except definition.Invalid as e:
            print("\n".join(e.reasons), file=sys.stderr)
            return 1
        print(f"{m.id}: accepted ({len(m.d['containers'])} container(s), {len(m.d.get('jobs') or [])} job(s))")
        return 0
    if len(argv) == 3 and argv[0] == "job":
        mods, refused = enabled()
        m = next((x for x in mods if x.id == argv[1]), None)
        if m is None:
            why = next((r for r in refused if r.startswith(argv[1] + " ")), "it is not in OWNER_MODULES")
            print(f"owner-modules: {argv[1]} is not on: {why}", file=sys.stderr)
            return 2
        return run_job(m, argv[2])
    if argv == ["openclaw"]:
        mods, refused = enabled()
        for line in refused:
            print(f"owner-modules: {line}", file=sys.stderr)
        print(json.dumps(openclaw(mods), indent=2))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
