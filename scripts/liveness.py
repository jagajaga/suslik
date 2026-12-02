#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Keeps the modules' services alive (docs/modules/owner-modules.md "Liveness"): the scheduler's `liveness` job.

    liveness.py                  check every watched service once; restart the ones that stopped answering
    liveness.py restart SERVICE  restart one watched service now (what the apps' Restart does), and forget its failures

Watched: the containers of the owner's modules that are on (scripts/owner_modules.py) and the services of the
extensions (label suslik.extension). A module's MCP container gets a real MCP call: initialize, then tools/list,
each within the module's liveness timeout; a server that hangs fails it, an open port alone does not pass it. Every
other watched container is judged by Docker's own health status (its healthcheck).

A service that fails FAILURES checks in a row is restarted (`docker restart`, through the stack's Docker proxy; never
the socket). After a restart it is left alone for a grace that doubles with each restart of the last hour (2, 4, 8
minutes). The fourth time within an hour it is not restarted again: it is marked broken, the owner is told once,
and the apps show it failed with a Restart button. A container that is not running (a job stopped it, or the owner)
is never touched. Each restart is printed to the job's log and kept in STATE/liveness.json (`history`).
Stdlib only.
"""
from __future__ import annotations

import contextlib
import fcntl
import http.client
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, NamedTuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
sys.path.insert(1, os.path.join(ROOT, "scripts"))
import instance_settings as settings  # noqa: E402

FAILURES = 3                  # failed checks in a row before a restart
TIMEOUT_S = 30                # one MCP request of the probe
GRACE_S = 120                 # after a restart: 2 min, doubled per restart of the last hour
MAX_PER_HOUR = 3
HOUR = 3600
HISTORY = 50
STATE_FILE = "liveness.json"
PROTOCOL = "2025-03-26"
EXT_LABEL, OWNER_LABEL = "suslik.extension", "suslik.owner-module"
SERVICE_LABEL, ONEOFF_LABEL = "com.docker.compose.service", "com.docker.compose.oneoff"

Call = Callable[..., tuple[int, str]]


class Target(NamedTuple):
    service: str              # the compose service
    title: str                # what the owner calls it
    kind: str                 # mcp | health
    url: str = ""             # mcp: the server's address on the modules network
    bearer: str = ""          # mcp: the file whose content is its key
    timeout: int = TIMEOUT_S
    failures: int = FAILURES


# ----------------------------------------------------------------------------- where

def state_path(env=os.environ, get=settings.get) -> str:
    base = env.get("MYBOT_STATE_DIR") or os.path.join(get("DATA_DIR") or os.path.join(ROOT, "state"),
                                                      "home", ".local", "state", "suslik")
    return os.path.join(base, STATE_FILE)


@contextlib.contextmanager
def _locked(path: str):
    """The state, read and written under a lock: the job and a Restart from the apps may meet."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        state.setdefault("services", {})
        state.setdefault("history", [])
        yield state
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, path)


def read(path: str | None = None) -> dict:
    """The state as the apps' rows read it: {services: {service: {broken, fails, ...}}, history: [...]}."""
    try:
        with open(path or state_path(), encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {"services": {}, "history": []}
    return state if isinstance(state, dict) else {"services": {}, "history": []}


# ----------------------------------------------------------------------------- the MCP probe

def _post(url: str, body: dict | None, headers: dict, timeout: float, method: str = "POST"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 - an address of the stack's own network


def _answer(resp, want_id: int, deadline: float) -> dict | None:
    """The JSON-RPC message with id `want_id` in a reply: plain JSON, or the data lines of an event stream."""
    kind = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
    if kind == "text/event-stream":
        while time.monotonic() < deadline:
            line = resp.readline(1 << 20)
            if not line:
                return None
            line = line.decode("utf-8", "replace").strip()
            if line.startswith("data:"):
                with contextlib.suppress(ValueError):
                    msg = json.loads(line[5:].strip())
                    if isinstance(msg, dict) and msg.get("id") == want_id:
                        return msg
        return None
    try:
        msg = json.loads(resp.read(4 << 20) or b"null")
    except ValueError:
        return None
    if isinstance(msg, list):
        msg = next((m for m in msg if isinstance(m, dict) and m.get("id") == want_id), None)
    return msg if isinstance(msg, dict) else None


def probe_mcp(url: str, key: str = "", timeout: float = TIMEOUT_S) -> str:
    """'' when the MCP server at `url` lists its tools within `timeout` a request; else why not (no secret in it)."""
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    # MCP servers guard against DNS rebinding and answer 421 to a Host they do not know: the module's name on the
    # modules network is one of those (the LinkedIn module did, 2026-12-02). localhost is what they all accept.
    port = urllib.parse.urlsplit(url).port
    headers["Host"] = f"localhost:{port}" if port else "localhost"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    session = ""
    try:
        start = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": PROTOCOL, "capabilities": {},
                            "clientInfo": {"name": "suslik-liveness", "version": "1"}}}
        with _post(url, start, headers, timeout) as r:
            session = r.headers.get("Mcp-Session-Id") or ""
            msg = _answer(r, 1, time.monotonic() + timeout)
        if not msg or "result" not in msg:
            return "initialize had no result"
        if session:
            headers["Mcp-Session-Id"] = session
        with contextlib.suppress(urllib.error.HTTPError), \
                _post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers, timeout) as r:
            r.read(1 << 16)
        with _post(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers, timeout) as r:
            msg = _answer(r, 2, time.monotonic() + timeout)
        if not msg or not isinstance((msg.get("result") or {}).get("tools"), list):
            return "tools/list had no list of tools"
        return ""
    except urllib.error.HTTPError as e:
        # It answered, and in time: a hung server answers nothing. A 4xx is the probe's own fault (a Host, a key, a
        # path) and never a reason to restart a working module; a 5xx is the server failing, and counts.
        return "" if 400 <= e.code < 500 else f"HTTP {e.code}"
    except http.client.HTTPException as e:    # a reply cut off or not HTTP
        return f"a broken reply ({e.__class__.__name__})"
    except (TimeoutError, OSError) as e:      # a timeout, a refused or reset connection
        reason = getattr(e, "reason", e)
        return "no answer within the timeout" if "timed out" in str(reason) or isinstance(reason, TimeoutError) \
            else f"cannot be reached ({reason.__class__.__name__})"
    finally:
        if session:                            # leave no session behind in the server
            with contextlib.suppress(Exception), _post(url, None, headers, 5, method="DELETE"):
                pass


# ----------------------------------------------------------------------------- what is watched

def _call(argv: list[str], timeout: float | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError as e:
        return 127, e.__class__.__name__
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def project(get=settings.get) -> str:
    return os.environ.get("COMPOSE_PROJECT_NAME") or get("COMPOSE_PROJECT_NAME") or "suslik"


def containers(call: Call = _call, get=settings.get, proj: str | None = None) -> dict[str, dict] | None:
    """{service: {name, state, status, ext, owner}} of this project's long-running containers; None when Docker
    cannot be asked."""
    fmt = "\t".join(f'{{{{.Label "{x}"}}}}' for x in (SERVICE_LABEL, EXT_LABEL, OWNER_LABEL, ONEOFF_LABEL))
    rc, out = call(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={proj or project(get)}",
                    "--format", "{{.Names}}\t{{.State}}\t{{.Status}}\t" + fmt], timeout=30)
    if rc != 0:
        return None
    seen = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 7 or not parts[3] or parts[6] == "True":
            continue
        seen[parts[3]] = {"name": parts[0], "state": parts[1], "status": parts[2], "ext": parts[4], "owner": parts[5]}
    return seen


def owner_targets(mods: list) -> list[Target]:
    """The watched containers of the owner's modules that are on (owner_modules.Module)."""
    import owner_modules as om
    out = []
    for m in mods:
        live = m.d.get("liveness") or {}
        mcp = m.d.get("mcp")
        probe = live.get("probe") or ("mcp" if mcp else "healthcheck")
        if probe == "none":
            continue
        timeout = om._duration_s(live["timeout"]) if "timeout" in live else TIMEOUT_S
        failures = int(live.get("failures", FAILURES))
        for c in m.d["containers"]:
            if probe == "mcp" and mcp and c["name"] == mcp["container"]:
                key = om._inside(m.folder, mcp["bearer"]) if mcp.get("bearer") else ""
                out.append(Target(c["name"], m.d["title"], "mcp", f"http://{om.ALIAS.format(c['name'])}:{mcp['port']}{mcp['path']}",
                                  key or "", timeout, failures))
            else:
                out.append(Target(c["name"], m.d["title"], "health", timeout=timeout, failures=failures))
    return out


def targets(seen: dict[str, dict], mods: list | None = None) -> list[Target]:
    """Every watched service: the owner's modules' (by their definitions), then each extension's service."""
    if mods is None:
        import owner_modules as om
        mods = om.enabled()[0]
    out = owner_targets(mods)
    have = {t.service for t in out}
    out += [Target(svc, row["ext"], "health") for svc, row in sorted(seen.items()) if row["ext"] and svc not in have]
    return out


def services_of(seen: dict[str, dict], ident: str) -> list[str]:
    """The services of one owner module or extension (by its labels), for a Restart that names the module."""
    return sorted(svc for svc, row in seen.items() if ident in (row["owner"], row["ext"]))


def _key(path: str) -> str:
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def check(t: Target, row: dict | None, probe: Callable[..., str] = probe_mcp) -> str | None:
    """None: not judged now (not running, still starting); '' it answers; else why it failed."""
    if not row or row["state"] != "running" or "(health: starting)" in row["status"]:
        return None
    if "(unhealthy)" in row["status"]:
        return "Docker reports it unhealthy"
    if t.kind == "mcp":
        why = probe(t.url, _key(t.bearer), t.timeout)
        return f"its MCP server failed a tools/list: {why}" if why else ""
    return ""


# ----------------------------------------------------------------------------- deciding

def step(rec: dict, why: str | None, now: float, failures: int = FAILURES) -> tuple[dict, str | None]:
    """One check's outcome applied to a service's record: (record, action). action: restart, broken (no more
    restarts: tell the owner), recovered (it answers again after it was broken) or None. Pure."""
    rec = {"fails": 0, "restarts": [], "broken": False, "grace_until": 0, **rec}
    rec["restarts"] = [t for t in rec["restarts"] if now - t < HOUR]
    if why is None or now < rec["grace_until"]:
        return rec, None
    if not why:
        action = "recovered" if rec["broken"] else None
        rec.update(fails=0, broken=False, why="")
        return rec, action
    rec["fails"] += 1
    rec["why"] = why[:300]
    if rec["broken"] or rec["fails"] < failures:
        return rec, None
    if len(rec["restarts"]) >= MAX_PER_HOUR:
        rec.update(broken=True, broken_at=now)
        return rec, "broken"
    rec["restarts"].append(now)
    rec.update(fails=0, grace_until=now + GRACE_S * 2 ** (len(rec["restarts"]) - 1), last_restart=now)
    return rec, "restart"


def _log(state: dict, now: float, service: str, event: str, why: str, by: str) -> None:
    state["history"] = (state["history"] + [{"at": int(now), "service": service, "event": event, "why": why[:300],
                                             "by": by}])[-HISTORY:]
    print(f"liveness: {service}: {event} ({by}): {why}", flush=True)


def _notify(text: str) -> None:
    subprocess.run([os.path.join(ROOT, "scripts", "notify-telegram.sh"), text], timeout=60, check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def restart_container(name: str, call: Call = _call) -> tuple[bool, str]:
    rc, out = call(["docker", "restart", "-t", "20", name], timeout=180)
    return rc == 0, "" if rc == 0 else (out.strip().splitlines() or ["docker restart failed"])[-1][:300]


def run(*, call: Call = _call, probe: Callable[..., str] = probe_mcp, notify: Callable[[str], None] = _notify,
        mods: list | None = None, path: str | None = None, now: Callable[[], float] = time.time) -> int:
    """One pass over every watched service. Exit 1 when Docker cannot be asked; else 0 (the failures are the
    services', told to the owner and shown in the apps, not this job's)."""
    seen = containers(call)
    if seen is None:
        print("liveness: Docker cannot be asked; nothing checked", file=sys.stderr)
        return 1
    watched = targets(seen, mods)
    outcomes = {t.service: check(t, seen.get(t.service), probe) for t in watched}   # outside the lock: slow
    with _locked(path or state_path()) as state:
        recs = state["services"]
        for gone in set(recs) - {t.service for t in watched}:
            recs.pop(gone)
        for t in watched:
            at = now()
            rec, action = step(recs.get(t.service, {}), outcomes[t.service], at, t.failures)
            if action == "restart":
                ok, err = restart_container(seen[t.service]["name"], call)
                _log(state, at, t.service, "restarted" if ok else "restart failed", rec["why"] if ok else err, "liveness")
            elif action == "broken":
                _log(state, at, t.service, "broken", rec["why"], "liveness")
                notify(f"{t.title} stopped answering, and restarting it {MAX_PER_HOUR} times in the last hour did not "
                       f"help ({rec['why']}). Open Settings ▸ Connections ▸ {t.title} and tap Restart, or ask me to "
                       "restart it.")
            elif action == "recovered":
                _log(state, at, t.service, "answers again", "", "liveness")
                notify(f"{t.title} answers again.")
            rec["title"] = t.title
            recs[t.service] = rec
    return 0


def note(svc: str, by: str, ok: bool = True, err: str = "", *, path: str | None = None,
         now: Callable[[], float] = time.time) -> None:
    """Record a restart someone asked for (the apps, the assistant's approved `restart`): logged, and when it worked
    the service's failures, restart budget and broken mark are forgotten and its grace starts again."""
    with _locked(path or state_path()) as state:
        at = now()
        _log(state, at, svc, "restarted" if ok else "restart failed", "asked for" if ok else err, by)
        if ok:
            state["services"][svc] = {**state["services"].get(svc, {}), "fails": 0, "restarts": [], "broken": False,
                                      "why": "", "grace_until": at + GRACE_S, "last_restart": at}


def restart(services: list[str], by: str, *, call: Call = _call, path: str | None = None, proj: str | None = None,
            now: Callable[[], float] = time.time) -> tuple[list[str], str]:
    """Restart these services now (the apps' Restart, the assistant's approved request): (restarted, why not).
    Their failures, restart budget and broken mark are forgotten, and the grace starts again."""
    seen = containers(call, proj=proj)
    if seen is None:
        return [], "Docker cannot be asked right now"
    done, why = [], ""
    for svc in services:
        row = seen.get(svc)
        if not row:
            why = why or f"{svc} is not running on this server"
            continue
        ok, err = restart_container(row["name"], call)
        note(svc, by, ok, err, path=path, now=now)
        if ok:
            done.append(svc)
        else:
            why = why or err
    return done, why


def main(argv: list[str]) -> int:
    if not argv:
        return run()
    if len(argv) == 2 and argv[0] == "restart":
        done, why = restart([argv[1]], "command line")
        if not done:
            print(f"liveness: {why}", file=sys.stderr)
            return 1
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
