# SPDX-License-Identifier: AGPL-3.0-only
"""The module doctor: the assistant looks after the owner's own modules (docs/modules/owner-modules.md "Module doctor").

  module.diagnose   read   what is wrong with one module, in facts and plain sentences (no approval)
  module.history    read   what was done to it, by whom, when and why, and how the doctor's tasks ended
  module.restart    low    restart its containers
  module.recreate   low    recreate them from its definition
  module.switch     low    switch it on or off (OWNER_MODULES)
  module.rollback   low    undo the last change the doctor made to it (definition, files, images)
  module.settings   high   change one field of one container of its module.json; the card shows the diff
  module.build      propose  build a candidate from its source, with a patch or without (a sandbox: nothing live)
  module.update     high   switch to a built candidate; the card shows the patch, its tests and soak

Reads are answered here through the stack's Docker proxy. Changes are left as tasks for the host job `module-doctor`
(scripts/module_doctor.py), which can build and retag images and write the module's folder, checks the module after the
change and rolls it back by itself when it does not answer. A module is only ever one the owner installed (its label
suslik.owner-module, or OWNER_MODULES), never a service of the stack.
"""
from __future__ import annotations

import json
import os
import re
import time

from . import store, verbs
from .execute import ANSI, Refused, base_state, project, write_setting
from .redact import cap

LABEL = "suslik.owner-module"
SVC_LABEL = "com.docker.compose.service"
IMAGE_REPO = "localhost/suslik-owner/{}"
LOG_LINES, LOG_CAP, DOCTOR_CAP = 80, 6000, 3000
BUILDS_PER_HOUR = 2
UNSET = "(unset)"                  # module.settings: remove this environment variable
LEAK_X, NEAR = 3, 0.8
VERBS_OF_MODULES = ("module.diagnose", "module.history", "module.restart", "module.recreate", "module.switch",
                    "module.rollback", "module.settings", "module.build", "module.update")


def root() -> str:
    return os.path.join(base_state(), "module-doctor")


def _load(path: str, default):
    return store.load_json(path, default)


# ----------------------------------------------------------------------------- which modules

def _rows(host, mid: str | None = None) -> list[dict]:
    filt = f"label={LABEL}" + (f"={mid}" if mid else "")
    fmt = "{{.Names}}\t{{.State}}\t{{.Status}}\t{{.Image}}\t" + f'{{{{.Label "{SVC_LABEL}"}}}}\t{{{{.Label "{LABEL}"}}}}' \
        + '\t{{.Label "com.docker.compose.oneoff"}}'
    rc, out = host.run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project()}",
                        "--filter", filt, "--format", fmt], timeout=30)
    rows = []
    for line in out.splitlines() if rc == 0 else []:
        p = line.split("\t")
        # a one-off run of a module's job (owner_modules: `run --rm`) is not the module: its healthcheck says nothing
        if len(p) in (6, 7) and p[6:] != ["True"] and re.fullmatch(verbs.NAME, p[4]) and re.fullmatch(verbs.NAME, p[5]):
            rows.append({"name": p[0], "state": p[1], "status": p[2], "image": p[3], "service": p[4], "module": p[5]})
    return rows


def modules(host) -> list[str]:
    """The owner's own modules: OWNER_MODULES and every module whose containers exist. Never a stack service."""
    named = [m for m in store.settings.get_list("OWNER_MODULES") if re.fullmatch(verbs.NAME, m)]
    return sorted(set(named) | {r["module"] for r in _rows(host)})


def _compose() -> dict:
    state = store.cfg("STATE_DIR") or os.path.join(store.ROOT, "state")
    state = state if os.path.isabs(state) else os.path.join(store.ROOT, state)
    data = _load(os.path.join(state, "owner-modules", "compose.json"), {})
    return data.get("services") or {} if isinstance(data, dict) else {}


# ----------------------------------------------------------------------------- reading

def _inspect(host, name: str) -> dict:
    fmt = ("{{.State.StartedAt}}\t{{.RestartCount}}\t{{.HostConfig.PidsLimit}}\t{{.HostConfig.Memory}}\t{{.Image}}\t"
           "{{if .State.Health}}{{.State.Health.Status}}{{end}}\t{{.State.ExitCode}}\t{{.State.OOMKilled}}\t"
           '{{index .Config.Labels "suslik.module-version"}}\t{{index .Config.Labels "suslik.doctor"}}')
    rc, out = host.run(["docker", "inspect", "-f", fmt, name], timeout=20)
    p = (out.rstrip("\n").split("\t") + [""] * 10)[:10] if rc == 0 else [""] * 10
    return {"started_at": p[0], "restarts": _int(p[1]), "pids_limit": _int(p[2]), "mem_limit_mb": _int(p[3]) // 2**20,
            "image_id": p[4][:19], "health": p[5], "exit_code": _int(p[6]), "oom_killed": p[7] == "true",
            "version": p[8], "doctor": p[9]}


def _stats(host, name: str) -> dict:
    rc, out = host.run(["docker", "stats", "--no-stream", "--format", "{{.PIDs}}\t{{.MemUsage}}\t{{.CPUPerc}}", name],
                       timeout=30)
    p = out.strip().split("\t") if rc == 0 else []
    if len(p) != 3:
        return {}
    return {"pids": _int(p[0]), "mem_mb": _mem_mb(p[1]), "cpu_pct": _pct(p[2])}


def _int(text) -> int:
    m = re.match(r"\s*(\d+)", str(text or ""))
    return int(m.group(1)) if m else 0


def _pct(text: str) -> float:
    m = re.match(r"\s*([\d.]+)", text or "")
    return round(float(m.group(1)), 1) if m else 0.0


def _mem_mb(text: str) -> int:
    m = re.match(r"\s*([\d.]+)\s*([KMGT]?i?B)", text or "")
    if not m:
        return 0
    scale = {"B": 1 / 2**20, "KiB": 1 / 1024, "KB": 1 / 1024, "MiB": 1, "MB": 1, "GiB": 1024, "GB": 1024}
    return round(float(m.group(1)) * scale.get(m.group(2), 1))


def _liveness() -> dict:
    data = _load(os.path.join(base_state(), "liveness.json"), {})
    return data if isinstance(data, dict) else {}


def findings(c: dict) -> list[str]:
    """Plain sentences about one container's facts (diagnose's `findings`). Pure."""
    out = []
    name, use, ins, live = c["service"], c.get("usage") or {}, c.get("inspect") or {}, c.get("liveness") or {}
    if c["state"] != "running":
        out.append(f"{name} is not running ({c['state']}, exit code {ins.get('exit_code', '?')})"
                   + ("; it ran out of memory" if ins.get("oom_killed") else "") + ".")
    if ins.get("health") == "unhealthy":
        out.append(f"{name}'s own health check fails.")
    pids, limit, start = use.get("pids", 0), ins.get("pids_limit", 0), use.get("pids_at_start", 0)
    if limit and pids >= NEAR * limit:
        out.append(f"{name} runs {pids} processes, close to its limit of {limit}: something in it starts processes and "
                   "does not end them (a leak). Restarting clears it for a while; the cause is in the module's code.")
    elif start and pids > LEAK_X * max(start, 4):
        out.append(f"{name} runs {pids} processes, {pids // max(start, 1)} times as many as when it started ({start}): "
                   "probably a process leak.")
    mem, mlimit = use.get("mem_mb", 0), ins.get("mem_limit_mb", 0)
    if mlimit and mem >= NEAR * mlimit:
        out.append(f"{name} uses {mem} MB of its {mlimit} MB of memory; at the limit it is killed.")
    if live.get("broken"):
        out.append(f"{name} stopped answering, and restarting it by itself did not help ({live.get('why', '')}).")
    elif live.get("fails"):
        out.append(f"{name} failed its last {live['fails']} liveness check(s): {live.get('why', '')}.")
    recent = [h for h in c.get("history", []) if h.get("event") == "restarted"]
    if len(recent) >= 2:
        out.append(f"{name} was restarted {len(recent)} times recently; a restart treats the symptom, not the cause.")
    if ins.get("restarts", 0) >= 3:
        out.append(f"Docker restarted {name} {ins['restarts']} times after it crashed.")
    return out


def v_diagnose(ops, args):
    mid, lines = args["name"], int(args.get("lines", LOG_LINES))
    host = ops.host
    rows = _rows(host, mid)
    compose = _compose()
    live = _liveness()
    usage = _load(os.path.join(root(), "usage.json"), {})
    out = []
    for r in rows:
        svc = r["service"]
        ins = _inspect(host, r["name"])
        now = _stats(host, r["name"]) if r["state"] == "running" else {}
        at_start = usage.get(svc) or {}
        if at_start.get("startedAt") == ins["started_at"]:
            now.update(pids_at_start=at_start.get("pidsAtStart", 0), mem_mb_at_start=at_start.get("memMbAtStart", 0))
        rc, log = host.run(["docker", "logs", "--tail", str(lines), r["name"]], timeout=40)
        spec = compose.get(svc) or {}
        doctor, label = "", ins.pop("doctor")
        if label and r["state"] == "running":
            try:
                cmd = json.loads(label)
            except ValueError:
                cmd = None
            if isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd):
                rc2, text = host.run(["docker", "exec", r["name"], *cmd], timeout=30)
                doctor = f"exit {rc2}\n" + cap(ops.redactor.text(ANSI.sub("", text)), DOCTOR_CAP)
        prev = host.run(["docker", "image", "inspect", "-f", "{{.Id}}", IMAGE_REPO.format(svc) + ":prev"], timeout=20)
        hist = [h for h in live.get("history", []) if h.get("service") == svc][-15:]
        c = {"service": svc, "state": r["state"], "status": r["status"], "image": r["image"], "inspect": ins,
             "usage": now, "liveness": (live.get("services") or {}).get(svc, {}), "history": hist,
             "settings": {"image": spec.get("image", r["image"]), "memory": spec.get("mem_limit"),
                          "pids": spec.get("pids_limit"), "environment": spec.get("environment") or {},
                          "built_here": "build" in spec},
             "previous_image_kept": prev[0] == 0, "doctor": doctor,
             "log": cap(ops.redactor.text(ANSI.sub("", log)), LOG_CAP) if rc == 0 else "no log"}
        c["findings"] = findings(c)
        out.append(c)
    if not rows:
        on = mid in store.settings.get_list("OWNER_MODULES")
        say = [f"{mid} has no containers: " + ("it is on, but its module.json may be refused or it was never started."
                                               if on else "it is off.")]
    else:
        say = [f for c in out for f in c["findings"]] or [f"{mid}: every container runs and answers; nothing looks wrong."]
    return " ".join(say)[:900], {"module": mid, "containers": ops.redactor.deep(out), "findings": say,
                                 "tasks": _tasks(mid)[-5:],
                                 "note": "logs, settings and the module's own check are redacted; keys are never read"}, None


def _tasks(mid: str) -> list[dict]:
    d = os.path.join(root(), "done")
    try:
        names = os.listdir(d)
    except OSError:
        return []
    out = [t for t in (_load(os.path.join(d, n), None) for n in names if n.endswith(".json"))
           if isinstance(t, dict) and t.get("module") == mid]
    return sorted(out, key=lambda t: t.get("at", 0))


def v_history(ops, args):
    mid = args["name"]
    svcs = {r["service"] for r in _rows(ops.host, mid)}
    hist = [h for h in _liveness().get("history", []) if h.get("service") in svcs]
    care = [{"at": r.get("created"), "verb": r.get("verb"), "args": r.get("args"), "reason": r.get("reason", ""),
             "state": r.get("state"), "approved_by": r.get("approved_by", "")}
            for r in store.records() if r.get("verb") in VERBS_OF_MODULES and (r.get("args") or {}).get("name") == mid]
    return f"{len(hist)} event(s), {len(care)} request(s)", ops.redactor.deep(
        {"module": mid, "events": hist[-40:], "requests": care[-40:], "tasks": _tasks(mid)[-20:]}), None


# ----------------------------------------------------------------------------- changing: tasks for the host job

def queue(ops, mid: str, action: str, args: dict | None = None) -> str:
    """Leave a task for scripts/module_doctor.py; one waiting task per module."""
    q = os.path.join(root(), "queue")
    os.makedirs(q, exist_ok=True)
    for n in os.listdir(q):
        t = _load(os.path.join(q, n), {})
        if isinstance(t, dict) and t.get("module") == mid:
            raise Refused(f"a task for {mid} is already waiting for the host; wait for it (module.history {mid})")
    rec = getattr(ops, "current", None) or {}
    tid = rec.get("id") or os.urandom(10).hex()
    task = {"id": tid, "module": mid, "action": action, "args": args or {}, "at": int(ops.now()),
            "why": rec.get("reason", "")[:300], "by": "assistant, approved by " + _who(rec.get("approved_by", ""))}
    tmp = os.path.join(q, f".{tid}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(task, f)
    os.replace(tmp, os.path.join(q, f"{tid}.json"))
    return tid


def _who(approved_by: str) -> str:
    if approved_by.startswith("grant:"):
        return "the owner (always allow)"
    return "the owner" if approved_by and not approved_by.startswith("assistant") else "nobody (no approval needed)"


def _wait(ops, tid: str, limit_s: int = 25) -> dict | None:
    """The task's outcome when the host job finishes it within `limit_s` (it runs every minute)."""
    path = os.path.join(root(), "done", f"{tid}.json")
    waited = 0
    while waited < limit_s:
        done = _load(path, None)
        if isinstance(done, dict) and done.get("state") == "done":
            return done
        ops.host.sleep(1)
        waited += 1
    return None


def _queued(ops, mid: str, action: str, args: dict | None = None, undo: dict | None = None):
    tid = queue(ops, mid, action, args)
    done = _wait(ops, tid, 2)
    if done is not None and not done.get("ok"):
        raise Refused(done.get("message", "the host could not do it"))
    # the task id stays in the data, not in the sentence the owner reads
    msg = done.get("message") if done else ("Asked: it is done within about a minute, and checked and undone by itself "
                                           "if the module does not answer after it. The module's history shows how it "
                                           "ended.")
    return msg, {"module": mid, "task": tid, **((done or {}).get("data") or {})}, undo or {"kind": "none"}


def v_restart(ops, args):
    return _queued(ops, args["name"], "restart")


def v_recreate(ops, args):
    return _queued(ops, args["name"], "recreate")


def v_switch(ops, args):
    mid, on = args["name"], args["state"] == "on"
    present = mid in store.settings.get_list("OWNER_MODULES")
    if present == on:
        raise Refused(f"{mid} is already {args['state']}")
    items = [m for m in store.settings.get_list("OWNER_MODULES") if m != mid] + ([mid] if on else [])
    old = write_setting("OWNER_MODULES", ",".join(items) if items else None)
    return _queued(ops, mid, "apply", undo={"kind": "module-care", "module": mid, "setting": old, "action": "apply"})


def v_rollback(ops, args):
    return _queued(ops, args["name"], "rollback")


def v_settings(ops, args):
    mid = args["name"]
    _check_setting(args)
    return _queued(ops, mid, "settings", {k: args[k] for k in ("container", "field", "value")},
                   undo={"kind": "module-care", "module": mid, "action": "rollback"})


def _check_setting(args) -> None:
    field, value = args["field"], args["value"]
    if value == UNSET and not field.startswith("env."):
        raise Refused(f"only an environment variable can be removed; {field} needs a value")
    if field == "memory" and not re.fullmatch(r"[1-9][0-9]{0,5}[mg]", value):
        raise Refused("memory must be a size such as 512m or 2g")
    if field == "pids" and not (re.fullmatch(r"\d{2,4}", value) and 16 <= int(value) <= 4096):
        raise Refused("pids must be a whole number from 16 to 4096")
    if field == "image" and not re.fullmatch(r"[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}", value):
        raise Refused("image must be pinned by digest (name:tag@sha256:...)")


def v_build(ops, args):
    mid = args["name"]
    hour_ago = ops.now() - 3600
    if len([t for t in _tasks(mid) + [t for m in modules(ops.host) if m != mid for t in _tasks(m)]
            if t.get("action") == "build" and t.get("at", 0) > hour_ago]) >= BUILDS_PER_HOUR:
        raise Refused(f"at most {BUILDS_PER_HOUR} builds an hour")
    tid = queue(ops, mid, "build", {"patch": args["patch"]} if args.get("patch") else {})
    if args.get("patch"):
        _diff_file(tid[:12], args["patch"], ops)
    return (f"building candidate {tid[:12]} of {mid} on the host (tests and a 60 s soak follow). Ask "
            f"`module.history {mid}` in a few minutes; when it is built, ask `module.update {tid[:12]}`."), \
        {"module": mid, "candidate": tid[:12]}, None


def _diff_file(cid: str, patch: str, ops) -> None:
    d = os.path.join(store.panel_dir(), "diffs")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"mod-{cid}.diff"), "w", encoding="utf-8") as f:
        f.write(ops.redactor.text(patch)[:120_000])


def candidate(cid: str) -> dict | None:
    rec = _load(os.path.join(root(), "candidates", cid, "candidate.json"), None)
    return rec if isinstance(rec, dict) else None


def v_update(ops, args):
    cid = args["candidate"]
    rec = candidate(cid) or {}
    return _queued(ops, rec.get("module", ""), "update", {"candidate": cid},
                   undo={"kind": "module-care", "module": rec.get("module", ""), "action": "rollback"})


def precheck(verb: str, args: dict, host) -> None:
    """Refuse before the owner is asked what could never run."""
    if verb == "module.update":
        rec = candidate(args["candidate"])
        if not rec:
            raise Refused("there is no candidate with this id; module.build makes one")
        if rec.get("state") != "built":
            raise Refused(f"the candidate is {rec.get('state')}: {rec.get('why', '')}")
    if verb == "module.settings":
        _check_setting(args)
        if args["container"] not in {r["service"] for r in _rows(host, args["name"])}:
            raise Refused(f"{args['name']} has no container {args['container']}")


def card(verb: str, args: dict, rid: str, ops) -> tuple[str, str | None]:
    """(extra line, diff id) for the owner's approval card: what exactly changes."""
    if verb == "module.settings":
        spec = _compose().get(args["container"]) or {}
        f, new = args["field"], args["value"]
        old = {"memory": spec.get("mem_limit"), "pids": spec.get("pids_limit"), "image": spec.get("image")}.get(f) \
            if not f.startswith("env.") else (spec.get("environment") or {}).get(f[4:])
        old_s = "(not set)" if old in (None, "") else str(old).replace("$$", "$")
        new_s = "(removed)" if new == UNSET else new
        diff = (f"--- {args['name']}/module.json\n+++ {args['name']}/module.json\n@@ container {args['container']} @@\n"
                f"-  {f}: {old_s}\n+  {f}: {new_s}\n")
        d = os.path.join(store.panel_dir(), "diffs")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"mod-{rid}.diff"), "w", encoding="utf-8") as fh:
            fh.write(ops.redactor.text(diff))
        return ops.redactor.text(f"{f}: {old_s} → {new_s}"), f"mod-{rid}"
    if verb == "module.update":
        rec = candidate(args["candidate"]) or {}
        tests = ", ".join(f"{s} {t}" for s, t in (rec.get("tests") or {}).items())
        soak = ", ".join(f"{s} {t}" for s, t in (rec.get("soak") or {}).items())
        what = f"{len(rec.get('files', []))} file(s) patched" if rec.get("patch") else "rebuilt from its source"
        line = f"{rec.get('module', '?')}: {what}; tests: {tests or 'none'}; soak: {soak or 'none'}; the old image is kept"
        has = os.path.exists(os.path.join(store.panel_dir(), "diffs", f"mod-{args['candidate']}.diff"))
        return line, (f"mod-{args['candidate']}" if has else None)
    return "", None


def undo(ops, rec: dict) -> None:
    """self-admin `undo` of a module change: put the setting back and/or roll the module back, through the host job."""
    if "setting" in rec:
        write_setting("OWNER_MODULES", rec.get("setting"))
    queue(ops, rec["module"], rec.get("action", "rollback"))


def pending_by_module(pending: list[dict]) -> dict:
    """{module: [{id, sentence, tier, expires}]} of the doctor's requests waiting for the owner, for the apps' module
    page (STATE/module-doctor/pending.json, read by the connector service)."""
    out: dict[str, list] = {}
    for p in pending:
        mid = module_of(p.get("verb", ""), p.get("args") or {})
        if mid:
            out.setdefault(mid, []).append({k: p.get(k) for k in ("id", "sentence", "tier", "expires")})
    return out


def module_of(verb: str, args: dict) -> str:
    if verb not in VERBS_OF_MODULES:
        return ""
    if verb == "module.update":
        return (candidate(str(args.get("candidate", ""))) or {}).get("module", "")
    return str(args.get("name", ""))


def publish(pending: list[dict]) -> None:
    try:
        os.makedirs(root(), exist_ok=True)
        store.save_json(os.path.join(root(), "pending.json"), {"at": int(time.time()), "modules": pending_by_module(pending)},
                        mode=0o644)        # the connector service reads it for the apps; ids and sentences only
    except OSError:
        pass


TABLE = {"module.diagnose": v_diagnose, "module.history": v_history, "module.restart": v_restart,
         "module.recreate": v_recreate, "module.switch": v_switch, "module.rollback": v_rollback,
         "module.settings": v_settings, "module.build": v_build, "module.update": v_update}
