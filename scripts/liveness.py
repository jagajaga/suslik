#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Keeps the modules' services alive (docs/modules/owner-modules.md "Liveness"): the scheduler's `liveness` job.

    liveness.py                  check every watched service once; restart the ones that stopped answering
    liveness.py restart SERVICE  restart one watched service now (what the apps' Restart does), and forget its failures
    liveness.py probe SERVICE    check one watched service once: exit 0 it answers, 1 it does not, 3 not judged now

Watched: the containers of the owner's modules that are on (scripts/owner_modules.py) and the services of the
extensions (label suslik.extension). A module's MCP container gets a real MCP call: initialize, then tools/list,
each within the module's liveness timeout; a server that hangs fails it, an open port alone does not pass it. Every
other watched container is judged by Docker's own health status (its healthcheck).

An MCP layer can keep answering while what is behind it (a headless browser) is stuck: tools/list passes and every
real call hangs. A module can name a cheap read-only `tool` in its liveness; it is called after tools/list, at most
every `every` (10 minutes by default; the checks between do not count either way), and a call that does not answer
within the timeout fails. It is never called unless named. A module can also set `maxPids` and `maxMemoryMb`: a
container above them (docker stats) fails the check, the way a leaking or stuck backend grows.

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
import re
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
TOOL_EVERY_S = 600            # a module's liveness tool: at most this often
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
    tool: str = ""            # mcp: a cheap read-only tool to call after tools/list ('' never)
    args: dict | None = None  # its arguments
    every: int = TOOL_EVERY_S  # how often the tool is called
    max_pids: int = 0         # more processes or threads than this fail the check (0: no limit)
    max_mem_mb: int = 0       # more memory (MiB) than this fails the check (0: no limit)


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


def _tool_failed(msg: dict | None, tool: str) -> str:
    """Why a tools/call reply shows a stuck backend, or ''. An answer is life (as a 4xx is): a JSON-RPC error (no such
    tool, wrong arguments) is the definition's fault, and a tool error the service's own, so neither restarts it;
    except a tool error that says it timed out, which is the hang the call is made to find."""
    if not msg:
        return "a test request got no answer"
    result = msg.get("result")
    if not isinstance(result, dict) or not result.get("isError"):
        return ""
    text = " ".join(str(c.get("text") or "") for c in result.get("content") or [] if isinstance(c, dict)).lower()
    return "a test request took too long inside it" if "timed out" in text or "timeout" in text else ""


def probe_mcp(url: str, key: str = "", timeout: float = TIMEOUT_S, tool: str = "", args: dict | None = None) -> str:
    """'' when the MCP server at `url` lists its tools (and, when `tool` is named, answers a call of it) within
    `timeout` a request; else why not (no secret in it)."""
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
            return "it did not answer the first request properly"
        if session:
            headers["Mcp-Session-Id"] = session
        with contextlib.suppress(urllib.error.HTTPError), \
                _post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers, timeout) as r:
            r.read(1 << 16)
        with _post(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers, timeout) as r:
            msg = _answer(r, 2, time.monotonic() + timeout)
        if not msg or not isinstance((msg.get("result") or {}).get("tools"), list):
            return "it did not list what it can do"
        if tool:
            call = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": tool, "arguments": args or {}}}
            with _post(url, call, headers, timeout) as r:
                return _tool_failed(_answer(r, 3, time.monotonic() + timeout), tool)
        return ""
    except urllib.error.HTTPError as e:
        # It answered, and in time: a hung server answers nothing. A 4xx is the probe's own fault (a Host, a key, a
        # path) and never a reason to restart a working module; a 5xx is the server failing, and counts.
        if 400 <= e.code < 500:
            return ""
        print(f"liveness: {url} answered HTTP {e.code}", file=sys.stderr)    # the code for the log, plain words for him
        return "it answered with a server error"
    except http.client.HTTPException as e:    # a reply cut off or not HTTP
        print(f"liveness: {url}: a broken reply ({e.__class__.__name__})", file=sys.stderr)
        return "its answer was cut off or garbled"
    except (TimeoutError, OSError) as e:      # a timeout, a refused or reset connection
        reason = getattr(e, "reason", e)
        if "timed out" in str(reason) or isinstance(reason, TimeoutError):
            return "it did not answer in time"
        print(f"liveness: {url} cannot be reached ({reason.__class__.__name__})", file=sys.stderr)
        return "it cannot be reached"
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
        limits = {"max_pids": int(live.get("maxPids") or 0), "max_mem_mb": int(live.get("maxMemoryMb") or 0)}
        for c in m.d["containers"]:
            if probe == "mcp" and mcp and c["name"] == mcp["container"]:
                key = om._inside(m.folder, mcp["bearer"]) if mcp.get("bearer") else ""
                every = om._duration_s(live["every"]) if "every" in live else TOOL_EVERY_S
                out.append(Target(c["name"], m.d["title"], "mcp", f"http://{om.ALIAS.format(c['name'])}:{mcp['port']}{mcp['path']}",
                                  key or "", timeout, failures, str(live.get("tool") or ""), live.get("args") or {},
                                  every, **limits))
            else:
                out.append(Target(c["name"], m.d["title"], "health", timeout=timeout, failures=failures, **limits))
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


_UNITS = {"b": 1 / 2**20, "kb": 1e3 / 2**20, "kib": 1 / 2**10, "mb": 1e6 / 2**20, "mib": 1.0, "gb": 1e9 / 2**20,
          "gib": 2**10, "tb": 1e12 / 2**20, "tib": 2**20}


def _mib(text: str) -> float | None:
    """'1.541GiB' -> MiB."""
    m = re.match(r"\s*([0-9.]+)\s*([A-Za-z]+)", text)
    if not m or m.group(2).lower() not in _UNITS:
        return None
    with contextlib.suppress(ValueError):
        return float(m.group(1)) * _UNITS[m.group(2).lower()]
    return None


def usage(names: list[str], call: Call = _call) -> dict[str, tuple[int, float]]:
    """{container: (processes and threads, memory MiB)} from one `docker stats --no-stream`; {} when it cannot be
    read (then no limit is judged: a missing number is never a failure)."""
    if not names:
        return {}
    rc, out = call(["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.PIDs}}\t{{.MemUsage}}", *names],
                   timeout=60)
    if rc != 0:
        return {}
    seen = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not parts[1].strip().isdigit():
            continue
        mem = _mib(parts[2].split("/")[0])
        if mem is not None:
            seen[parts[0].strip()] = (int(parts[1]), mem)
    return seen


def _over(t: Target, used: tuple[int, float] | None) -> str:
    if not used:
        return ""
    pids, mem = used
    if t.max_pids and pids > t.max_pids:
        return f"it runs {pids} processes and threads, more than its limit of {t.max_pids}"
    if t.max_mem_mb and mem > t.max_mem_mb:
        return f"it uses {mem:.0f} MB of memory, more than its limit of {t.max_mem_mb} MB"
    return ""


def check(t: Target, row: dict | None, probe: Callable[..., str] = probe_mcp, used: tuple[int, float] | None = None,
          tool_due: bool = True) -> str | None:
    """None: not judged now (not running, still starting; or only the tools listed while its tool is not due);
    '' it answers; else why it failed."""
    if not row or row["state"] != "running" or "(health: starting)" in row["status"]:
        return None
    if "(unhealthy)" in row["status"]:
        return "it reports itself unhealthy"
    over = _over(t, used)
    if over:
        return over
    if t.kind == "mcp":
        tool = t.tool if tool_due else ""
        why = probe(t.url, _key(t.bearer), t.timeout, tool, t.args) if tool else probe(t.url, _key(t.bearer), t.timeout)
        if why:
            return f"it failed its health check: {why}"
        if t.tool and not tool_due:
            return None             # the layer answers; whether the backend does is only known when the tool is due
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
    limited = [seen[t.service]["name"] for t in watched if (t.max_pids or t.max_mem_mb) and t.service in seen]
    used = usage(limited, call) if limited else {}
    before, start = read(path or state_path())["services"], now()
    due = {t.service for t in watched
           if t.tool and start - float((before.get(t.service) or {}).get("tool_at") or 0) >= t.every
           and start >= float((before.get(t.service) or {}).get("grace_until") or 0)}   # not on a starting backend
    outcomes = {t.service: check(t, seen.get(t.service), probe, used.get((seen.get(t.service) or {}).get("name", "")),
                                 t.service in due)
                for t in watched}                                                    # outside the lock: slow
    with _locked(path or state_path()) as state:
        recs = state["services"]
        for gone in set(recs) - {t.service for t in watched}:
            recs.pop(gone)
        for t in watched:
            at = now()
            rec, action = step(recs.get(t.service, {}), outcomes[t.service], at, t.failures)
            if t.service in due and outcomes[t.service] is not None:
                rec["tool_at"] = start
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


def event(svc: str, what: str, why: str, by: str, *, path: str | None = None,
          now: Callable[[], float] = time.time) -> None:
    """Log something done to a service by someone else (the module doctor: scripts/module_doctor.py) in the same
    history the apps' module page reads."""
    with _locked(path or state_path()) as state:
        _log(state, now(), svc, what, why, by)


def probe_one(svc: str, *, call: Call = _call, probe: Callable[..., str] = probe_mcp, mods: list | None = None) -> str | None:
    """One check of one watched service now (the module doctor's after a change): None not judged (not running,
    still starting, not watched), '' it answers, else why not."""
    seen = containers(call)
    if seen is None:
        return None
    t = next((t for t in targets(seen, mods) if t.service == svc), None)
    return None if t is None else check(t, seen.get(svc), probe)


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
    if len(argv) == 2 and argv[0] == "probe":
        why = probe_one(argv[1])
        print("answers" if why == "" else "not judged now" if why is None else why)
        return 0 if why == "" else 3 if why is None else 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
