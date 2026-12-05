#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The module doctor's hands on the host (docs/modules/owner-modules.md "Module doctor"): the `module-doctor` job.

    module_doctor.py work     record the resource use of the owner's modules, then do the queued fixes (quiet when idle)

Self-administration (selfadmin/modcare.py) decides, with the owner's approval, what is done to one of the owner's own
modules, and leaves it as a task in STATE/module-doctor/queue/. It cannot do it itself: it reaches Docker only through
the stack's proxy, which can neither build an image nor retag one, and it does not mount the modules' folders. This
job runs on the host and does it:

  restart    docker restart of the module's containers
  recreate   `scripts/stack up --force-recreate` of its services, then the check below
  apply      `scripts/stack up` after OWNER_MODULES changed (switched on), or its containers stopped (switched off)
  settings   one field of one container in module.json (env.NAME, memory, pids, image), the old file kept
  build      a candidate: the module's folder copied (its state, mounts and key left out), a patch applied to files of
             a build context only, each built container built as localhost/suslik-owner/<svc>:cand-<id> (a patched
             build with no network), its `test` run with no network, read-only, no capability, and a 60 s soak that
             fails when the number of processes keeps growing. Nothing live changes.
  update     the candidate goes live: each image's current :local is kept as :prev, the patched files are written
             (the old ones kept), the candidate is tagged :local, the services are recreated, then the check below
  rollback   the last change undone: module.json and files restored, :prev tagged :local, the services recreated

After a recreate, a settings change or an update the module must run and answer the liveness probe (scripts/liveness.py
probe, run in the scheduler, which is on the modules network) within 3 minutes; when it does not, the change is rolled
back at once by itself. Every step is logged in STATE/liveness.json's history (what the apps' module page shows) and the
outcome in STATE/module-doctor/done/<task>.json, which self-administration reads. A task only ever names a module the
owner installed: the containers are found by the module's label, never a service of the stack. Stdlib only.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Callable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
sys.path.insert(1, os.path.join(ROOT, "scripts"))
import liveness  # noqa: E402
import owner_modules as om  # noqa: E402

TASK_RE = re.compile(r"^[a-f0-9]{16,24}$")
CAND_RE = re.compile(r"^[a-f0-9]{8,24}$")
ACTIONS = ("restart", "recreate", "apply", "settings", "build", "update", "rollback")
FIELD_RE = re.compile(r"^(env\.[A-Z][A-Z0-9_]{0,63}|memory|pids|image)$")
VERIFY_S, VERIFY_EVERY_S = 180, 10
SOAK_S, SOAK_FIRST_S = 60, 10
TEST_TIMEOUT_S, BUILD_TIMEOUT_S = 600, 1800
MAX_PATCH = 400_000
UNSET = "(unset)"                  # module.settings: remove this environment variable

Call = Callable[..., tuple[int, str]]


def _call(argv: list[str], timeout: float | None = 120, cwd: str | None = None, stdin: str | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd or ROOT,
                           input=stdin, errors="replace", stdin=None if stdin is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out"
    except OSError as e:
        return 127, e.__class__.__name__
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def base(path: str | None = None) -> str:
    """STATE/module-doctor, beside liveness.json (self-administration's container mounts the same directory)."""
    return os.path.join(os.path.dirname(path or liveness.state_path()), "module-doctor")


def _load(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class Doctor:
    def __init__(self, *, call: Call = _call, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], float] = time.time, root: str | None = None, live_path: str | None = None,
                 modules: Callable[[], list] | None = None, folder_of: Callable[[str], str | None] | None = None):
        self.call, self.sleep, self.now = call, sleep, now
        self.live_path = live_path
        self.root = root or base(live_path)
        self._modules = modules or (lambda: om.enabled()[0])
        self._folder_of = folder_of or (lambda mid: os.path.join(om.modules_dir(), mid) if om.modules_dir() else None)

    # ------------------------------------------------------------------------- what there is
    def proj(self) -> str:
        return liveness.project()

    def module(self, mid: str):
        """The checked definition of an installed module (on or off), or None."""
        folder = self._folder_of(mid)
        if not folder or not om.ID_RE.match(mid):
            return None
        try:
            return om.load(folder, parent=os.path.dirname(folder))
        except om.definition.Invalid:
            return None

    def containers(self, mid: str) -> dict[str, dict]:
        """{service: row} of this module's containers, found by the module's own label."""
        seen = liveness.containers(self.call) or {}
        return {svc: row for svc, row in seen.items() if row.get("owner") == mid}

    def log(self, svc: str, what: str, why: str, by: str) -> None:
        liveness.event(svc, what, why[:300], by, path=self.live_path, now=self.now)

    # ------------------------------------------------------------------------- resource use
    def usage(self) -> dict:
        """pids, memory and CPU of every owner-module container now, and at the start of its current run (the first
        time this job saw that run): usage.json, which the apps' module page and the doctor's diagnosis read."""
        path = os.path.join(self.root, "usage.json")
        old = _load(path, {})
        proj = self.proj()
        fmt = '{{.Name}}\t{{.PIDs}}\t{{.MemUsage}}\t{{.CPUPerc}}'
        names = {r["name"]: (svc, r) for svc, r in (liveness.containers(self.call, proj=proj) or {}).items()
                 if r.get("owner") and r["state"] == "running"}
        if not names:
            _save(path, {})
            return {}
        rc, out = self.call(["docker", "stats", "--no-stream", "--format", fmt, *sorted(names)], timeout=60)
        rows = {}
        for line in out.splitlines() if rc == 0 else []:
            parts = line.split("\t")
            if len(parts) != 4 or parts[0] not in names:
                continue
            svc, row = names[parts[0]]
            rc2, info = self.call(["docker", "inspect", "-f",
                                   "{{.State.StartedAt}}\t{{.HostConfig.PidsLimit}}\t{{.HostConfig.Memory}}\t"
                                   "{{.RestartCount}}", parts[0]], timeout=20)
            started, pids_limit, mem_limit, restarts = (info.strip().split("\t") + ["", "", "", ""])[:4] if rc2 == 0 \
                else ("", "", "", "")
            now = {"container": svc, "module": row["owner"], "pids": _int(parts[1]), "memMb": _mem_mb(parts[2]),
                   "cpuPct": _pct(parts[3]), "pidsLimit": _int(pids_limit), "memLimitMb": round(_int(mem_limit) / 2**20),
                   "startedAt": started, "restarts": _int(restarts), "at": int(self.now())}
            prev = old.get(svc) or {}
            if prev.get("startedAt") == started and "pidsAtStart" in prev:
                now.update(pidsAtStart=prev["pidsAtStart"], memMbAtStart=prev["memMbAtStart"])
            else:
                now.update(pidsAtStart=now["pids"], memMbAtStart=now["memMb"])
            rows[svc] = now
        if rc == 0:
            _save(path, rows)
        return rows

    # ------------------------------------------------------------------------- compose and images
    def stack(self, *words: str, timeout: int = 900) -> tuple[int, str]:
        return self.call([os.path.join(ROOT, "scripts", "stack"), *words], timeout=timeout)

    def image(self, svc: str, tag: str = "local") -> str:
        return om.IMAGE.format(svc).rsplit(":", 1)[0] + f":{tag}"

    def tag(self, src: str, dst: str) -> bool:
        return self.call(["docker", "image", "tag", src, dst], timeout=60)[0] == 0

    def image_id(self, ref: str) -> str:
        rc, out = self.call(["docker", "image", "inspect", "-f", "{{.Id}}", ref], timeout=30)
        return out.strip() if rc == 0 else ""

    def verify(self, mid: str, svcs: list[str]) -> str:
        """'' when every service runs and answers the liveness probe twice in a row within VERIFY_S; else why not."""
        waited, good = 0, 0
        why = "it did not start"
        while waited <= VERIFY_S:
            rows = self.containers(mid)
            bad = [s for s in svcs if (rows.get(s) or {}).get("state") != "running" or "(unhealthy)" in (rows.get(s) or {}).get("status", "")]
            if bad:
                why, good = f"{bad[0]} is not running and healthy", 0
            else:
                answers = [self.probe(s) for s in svcs]
                failing = [w for w in answers if w]
                if failing:
                    why, good = failing[0], 0
                elif all(w == "" for w in answers):
                    good += 1
                    if good >= 2:
                        return ""
            self.sleep(VERIFY_EVERY_S)
            waited += VERIFY_EVERY_S
        return why[:300]

    def probe(self, svc: str) -> str | None:
        """The liveness probe of one service, run where the modules network is: in the scheduler when the stack has one,
        else here. None: not judged yet."""
        sched = f"{self.proj()}-{om.SCHEDULER}-1"
        rc, out = self.call(["docker", "exec", sched, "python3", "scripts/liveness.py", "probe", svc], timeout=120)
        if rc == 127 or "No such container" in out:
            rc, out = self.call([sys.executable, os.path.join(ROOT, "scripts", "liveness.py"), "probe", svc], timeout=120)
        if rc == 0:
            return ""
        if rc == 3:
            return None
        return (out.strip().splitlines() or ["it did not answer"])[-1][:300]

    # ------------------------------------------------------------------------- backups
    def backup_dir(self, mid: str) -> str:
        return os.path.join(self.root, "modules", mid, "backup")

    def keep(self, m, *, images: list[str] = (), files: list[str] = (), definition: bool = False, what: str = "") -> dict:
        """Keep what a change replaces: :prev of each image, a copy of module.json and of each file. The record is what
        rollback restores."""
        d = self.backup_dir(m.id)
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(os.path.join(d, "files"), exist_ok=True)
        rec = {"at": int(self.now()), "what": what, "images": {}, "files": [], "definition": False}
        for svc in images:
            if self.image_id(self.image(svc)) and self.tag(self.image(svc), self.image(svc, "prev")):
                rec["images"][svc] = self.image_id(self.image(svc, "prev"))
        for rel in files:
            src = os.path.join(m.folder, rel)
            dst = os.path.join(d, "files", rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.isfile(src):
                shutil.copy2(src, dst)
                rec["files"].append({"path": rel, "existed": True})
            else:
                rec["files"].append({"path": rel, "existed": False})
        if definition:
            shutil.copy2(os.path.join(m.folder, om.DEFINITION), os.path.join(d, om.DEFINITION))
            rec["definition"] = True
        _save(os.path.join(d, "last.json"), rec)
        return rec

    def restore(self, m) -> tuple[list[str], str]:
        """Put back what the last change replaced: (services to recreate, '' or why not)."""
        d = self.backup_dir(m.id)
        rec = _load(os.path.join(d, "last.json"), None)
        if not rec or rec.get("restored"):
            return [], "there is no earlier version of this module kept to go back to"
        if rec.get("definition"):
            shutil.copy2(os.path.join(d, om.DEFINITION), os.path.join(m.folder, om.DEFINITION))
        for f in rec.get("files", []):
            live = os.path.join(m.folder, f["path"])
            if f["existed"]:
                shutil.copy2(os.path.join(d, "files", f["path"]), live)
            else:
                with contextlib.suppress(OSError):
                    os.remove(live)
        for svc in rec.get("images", {}):
            self.tag(self.image(svc, "prev"), self.image(svc))
        rec["restored"] = int(self.now())
        _save(os.path.join(d, "last.json"), rec)
        return [c["name"] for c in m.d["containers"]], ""

    # ------------------------------------------------------------------------- the actions
    def do(self, task: dict) -> tuple[bool, str, dict]:
        mid, action, args, by = task.get("module", ""), task.get("action"), task.get("args") or {}, task.get("by", "owner")
        m = self.module(mid)
        if m is None:
            return False, f"{mid} is not a module installed in the modules folder, or its module.json is refused", {}
        svcs = [c["name"] for c in m.d["containers"]]
        why_text = task.get("why", "")
        if action == "restart":
            done, why = liveness.restart(svcs, by, call=self.call, path=self.live_path, now=self.now)
            return (bool(done) and not why), (f"restarted {', '.join(done)}" if done else why), {}
        if action == "recreate":
            rc, out = self.stack("up", "-d", "--no-build", "--no-deps", "--force-recreate", *svcs)
            return self._after(m, svcs, rc, out, "recreated", why_text, by, rollback=False)
        if action == "apply":
            if mid in om.settings.get_list("OWNER_MODULES"):
                rc, out = self.stack("up", "-d", "--no-build")
                return self._after(m, svcs, rc, out, "switched on", why_text, by, rollback=False)
            for svc, row in self.containers(mid).items():
                self.call(["docker", "stop", "-t", "20", row["name"]], timeout=120)
                self.log(svc, "switched off", why_text, by)
            return True, f"{m.d['title']} is off", {}
        if action == "settings":
            return self.settings(m, args, why_text, by)
        if action == "build":
            return self.build(m, args, task.get("id", ""))
        if action == "update":
            return self.update(m, args, why_text, by)
        if action == "rollback":
            back, why = self.restore(m)
            if why:
                return False, why, {}
            rc, out = self.stack("up", "-d", "--no-build", "--no-deps", "--force-recreate", *back)
            return self._after(m, back, rc, out, "rolled back", why_text, by, rollback=False)
        return False, "unknown action", {}

    def _after(self, m, svcs, rc, out, what, why_text, by, *, rollback: bool) -> tuple[bool, str, dict]:
        """Check the module after a change; roll the change back by itself when it does not come up and answer."""
        problem = "" if rc == 0 else ((out.strip().splitlines() or ["the stack did not start it"])[-1][:300])
        if not problem:
            problem = self.verify(m.id, svcs)
        if not problem:
            for svc in svcs:
                self.log(svc, what, why_text, by)
            return True, f"{m.d['title']}: {what}; it runs and answers", {}
        for svc in svcs:
            self.log(svc, f"{what}, then failed", problem, by)
        if not rollback:
            return False, f"{m.d['title']}: {what}, but it does not run and answer: {problem}", {}
        back, why = self.restore(m)
        if why:
            return False, f"{m.d['title']} does not answer after the change ({problem}), and {why}", {}
        self.stack("up", "-d", "--no-build", "--no-deps", "--force-recreate", *back)
        later = self.verify(m.id, back)
        for svc in back:
            self.log(svc, "rolled back by itself", problem, "module doctor")
        return False, (f"{m.d['title']} did not answer after the change ({problem}), so it was rolled back by itself"
                       + ("; it answers again" if not later else f"; it still does not answer: {later}")), {"rolled_back": True}

    def settings(self, m, args: dict, why_text: str, by: str) -> tuple[bool, str, dict]:
        field, value, cname = args.get("field", ""), args.get("value", ""), args.get("container", "")
        if not FIELD_RE.match(field):
            return False, "this setting cannot be changed by the doctor", {}
        path = os.path.join(m.folder, om.DEFINITION)
        d = _load(path, None)
        c = next((c for c in (d or {}).get("containers", []) if c.get("name") == cname), None)
        if c is None:
            return False, f"{m.id} has no container {cname}", {}
        if field == "image" and "image" not in c:
            return False, f"{cname} is built from the module's source; rebuild it instead", {}
        if field.startswith("env."):
            env = c.setdefault("environment", {})
            if value in ("", UNSET):
                env.pop(field[4:], None)
            else:
                env[field[4:]] = value
            if not env:
                c.pop("environment")
        elif field == "pids":
            c["pids"] = int(value)
        else:
            c[field] = value
        self.keep(m, definition=True, what=f"{cname} {field}")
        _save(path, d)
        try:
            om.load(m.folder, parent=os.path.dirname(m.folder))
        except om.definition.Invalid as e:
            self.restore(m)
            return False, f"the new module.json is refused, nothing changed: {'; '.join(e.reasons)[:300]}", {}
        rc, out = self.stack("up", "-d", "--no-build", "--no-deps", *[x["name"] for x in m.d["containers"]])
        return self._after(m, [x["name"] for x in m.d["containers"]], rc, out, f"settings changed ({field})",
                           why_text, by, rollback=True)

    # -- candidates
    def cand_dir(self, cid: str) -> str:
        return os.path.join(self.root, "candidates", cid)

    def build(self, m, args: dict, tid: str) -> tuple[bool, str, dict]:
        cid = tid[:12] if CAND_RE.match(tid[:12]) else ""
        if not cid:
            return False, "bad task id", {}
        built = [c for c in m.d["containers"] if "build" in c]
        if not built:
            return False, f"{m.d['title']} runs someone else's image; a newer one is a settings change of its image", {}
        d = self.cand_dir(cid)
        src = os.path.join(d, "src")
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
        skip = self._private(m)
        shutil.copytree(m.folder, src, symlinks=True,
                        ignore=lambda dirpath, names: [n for n in names
                                                       if os.path.relpath(os.path.join(dirpath, n), m.folder) in skip])
        patch = args.get("patch") or ""
        touched: list[str] = []
        if patch:
            if len(patch) > MAX_PATCH:
                return False, "the patch is too large", {}
            rc, out = self.call(["git", "apply", "--numstat", "-"], cwd=src, stdin=patch, timeout=60)
            if rc != 0:
                return False, "the patch does not apply: " + out.strip()[:300], {}
            touched = [line.split("\t")[2] for line in out.splitlines() if line.count("\t") >= 2]
            contexts = [os.path.normpath(c["build"]["context"]) for c in built]
            for rel in touched:
                n = os.path.normpath(rel)
                if n.startswith("..") or os.path.isabs(n) or n == om.DEFINITION or n in skip \
                        or not any(n == ctx or n.startswith(ctx.rstrip("/") + "/") or ctx == "." for ctx in contexts):
                    return False, f"the patch changes {rel[:120]}, which is not a source file of a build context", {}
            rc, out = self.call(["git", "apply", "-"], cwd=src, stdin=patch, timeout=60)
            if rc != 0:
                return False, "the patch does not apply: " + out.strip()[:300], {}
        rec = {"id": cid, "module": m.id, "created": int(self.now()), "patch": bool(patch), "files": touched,
               "images": {}, "tests": {}, "soak": {}, "state": "building"}
        for c in built:
            ref = self.image(c["name"], f"cand-{cid}")
            argv = ["docker", "build", "-t", ref, "-f", os.path.join(src, c["build"]["context"],
                                                                         c["build"].get("dockerfile", "Dockerfile")),
                    "--label", f"com.docker.compose.project={self.proj()}",
                    "--label", f"{om.KEEP_LABEL}=true"]    # it becomes :local, the one before it :prev: no prune takes them
            if patch:
                argv += ["--network", "none"]        # unreviewed code: it builds from what it has
            rc, out = self.call([*argv, os.path.join(src, c["build"]["context"])], timeout=BUILD_TIMEOUT_S)
            if rc != 0:
                rec["state"] = "failed"
                rec["why"] = f"{c['name']} does not build: " + (out.strip().splitlines() or [""])[-1][:300]
                _save(os.path.join(d, "candidate.json"), rec)
                self._drop(rec)
                return False, rec["why"], {"candidate": cid}
            rec["images"][c["name"]] = ref
            rec["tests"][c["name"]] = self.test(c, ref)
            rec["soak"][c["name"]] = self.soak(c, ref, cid)
        bad = [f"{s}: tests {t}" for s, t in rec["tests"].items() if t.startswith("failed")] + \
              [f"{s}: {r}" for s, r in rec["soak"].items() if r.startswith("failed")]
        rec["state"] = "failed" if bad else "built"
        rec["why"] = "; ".join(bad)[:300]
        _save(os.path.join(d, "candidate.json"), rec)
        if patch:
            with open(os.path.join(d, "patch.diff"), "w", encoding="utf-8") as f:
                f.write(patch)
        if bad:
            self._drop(rec)
            return False, f"the candidate {cid} is not good: {rec['why']}", {"candidate": cid}
        return True, f"candidate {cid} is built and passed its checks; module.update {cid} switches to it", {"candidate": cid}

    def _drop(self, rec: dict) -> None:
        """Remove the images of a candidate that will never go live: their label keeps them from any prune."""
        for ref in rec["images"].values():
            self.call(["docker", "image", "rm", ref], timeout=60)

    def _private(self, m) -> set[str]:
        """Paths of the folder a candidate never gets: its state, what it mounts, its key."""
        out = {"state"}
        for c in m.d["containers"]:
            out |= {os.path.normpath(x["source"]) for x in c.get("mounts") or []}
        if (m.d.get("mcp") or {}).get("bearer"):
            out.add(os.path.normpath(m.d["mcp"]["bearer"]))
        return out

    def _sandbox(self) -> list[str]:
        return ["--network", "none", "--read-only", "--tmpfs", "/tmp:size=128m", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges:true", "--pids-limit", "256", "--memory", "1g", "--cpus", "1",
                "--label", f"com.docker.compose.project={self.proj()}"]

    def test(self, c: dict, ref: str) -> str:
        if not c.get("test"):
            return "none declared"
        rc, out = self.call(["docker", "run", "--rm", *self._sandbox(), "--entrypoint", c["test"][0], ref, *c["test"][1:]],
                            timeout=TEST_TIMEOUT_S)
        return "passed" if rc == 0 else "failed: " + (out.strip().splitlines() or [""])[-1][:200]

    def soak(self, c: dict, ref: str, cid: str) -> str:
        """Run the candidate for SOAK_S with no network: 'failed' when its processes keep multiplying."""
        name = f"{self.proj()}-doctor-soak-{cid}-{c['name']}"[:120]
        rc, _ = self.call(["docker", "run", "-d", "--name", name, *self._sandbox(), ref, *(c.get("command") or [])], timeout=60)
        if rc != 0:
            return "not run"
        try:
            self.sleep(SOAK_FIRST_S)
            first = self._pids(name)
            self.sleep(SOAK_S - SOAK_FIRST_S)
            last = self._pids(name)
        finally:
            self.call(["docker", "rm", "-f", name], timeout=60)
        if first is None or last is None:
            return "stopped by itself without its folder's files (not judged)"
        if last > max(2 * first, first + 32):
            return f"failed: its processes grew from {first} to {last} in {SOAK_S} s"
        return f"steady ({first} to {last} processes)"

    def _pids(self, name: str) -> int | None:
        rc, out = self.call(["docker", "stats", "--no-stream", "--format", "{{.PIDs}}", name], timeout=30)
        return _int(out.strip()) if rc == 0 and out.strip().isdigit() and _int(out.strip()) > 0 else None

    def update(self, m, args: dict, why_text: str, by: str) -> tuple[bool, str, dict]:
        cid = args.get("candidate", "")
        rec = _load(os.path.join(self.cand_dir(cid), "candidate.json"), None) if CAND_RE.match(cid) else None
        if not rec or rec.get("module") != m.id:
            return False, "there is no such candidate for this module", {}
        if rec.get("state") != "built":
            return False, f"the candidate is {rec.get('state')}, not ready", {}
        images = [s for s, ref in rec["images"].items() if self.image_id(ref)]
        if len(images) != len(rec["images"]):
            return False, "the candidate's image is gone; build it again", {}
        self.keep(m, images=images, files=rec.get("files", []), what=f"update to candidate {cid}")
        src = os.path.join(self.cand_dir(cid), "src")
        for rel in rec.get("files", []):
            live = os.path.join(m.folder, rel)
            if os.path.isfile(os.path.join(src, rel)):
                os.makedirs(os.path.dirname(live), exist_ok=True)
                shutil.copy2(os.path.join(src, rel), live)
            else:
                with contextlib.suppress(OSError):
                    os.remove(live)
        for svc in images:
            self.tag(rec["images"][svc], self.image(svc))
        rec["state"] = "used"
        _save(os.path.join(self.cand_dir(cid), "candidate.json"), rec)
        svcs = [c["name"] for c in m.d["containers"]]
        rc, out = self.stack("up", "-d", "--no-build", "--no-deps", "--force-recreate", *svcs)
        return self._after(m, svcs, rc, out, f"updated (candidate {cid})", why_text, by, rollback=True)

    # ------------------------------------------------------------------------- the queue
    def work(self) -> int:
        os.makedirs(self.root, exist_ok=True)
        with open(os.path.join(self.root, ".lock"), "a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return 0                              # the last run still builds or checks: it carries on
            return self._work()

    def _work(self) -> int:
        with contextlib.suppress(Exception):
            self.usage()
        q = os.path.join(self.root, "queue")
        try:
            names = sorted(n for n in os.listdir(q) if n.endswith(".json") and TASK_RE.match(n[:-5]))
        except OSError:
            return 0
        for name in names:
            path = os.path.join(q, name)
            task = _load(path, None)
            done = os.path.join(self.root, "done", name)
            with contextlib.suppress(OSError):
                os.remove(path)
            if not isinstance(task, dict) or task.get("id") != name[:-5] or task.get("action") not in ACTIONS:
                _save(done, {"id": name[:-5], "ok": False, "message": "not a task", "at": int(self.now())})
                continue
            _save(done, {"id": task["id"], "state": "running", "at": int(self.now())})
            try:
                ok, message, data = self.do(task)
            except Exception as e:  # noqa: BLE001 - one broken task must not stop the others
                ok, message, data = False, f"internal error ({e.__class__.__name__})", {}
            print(f"module-doctor: {task['module']}: {task['action']}: {'ok' if ok else 'failed'}: {message}", flush=True)
            _save(done, {"id": task["id"], "module": task["module"], "action": task["action"], "ok": ok,
                         "message": message[:600], "data": data, "at": int(self.now()), "state": "done"})
        return 0


def _int(text: str) -> int:
    m = re.match(r"\s*(\d+)", text or "")
    return int(m.group(1)) if m else 0


def _pct(text: str) -> float:
    m = re.match(r"\s*([\d.]+)", text or "")
    return round(float(m.group(1)), 1) if m else 0.0


def _mem_mb(text: str) -> int:
    """`docker stats` MemUsage, '123.4MiB / 1GiB' -> 123."""
    m = re.match(r"\s*([\d.]+)\s*([KMGT]?i?B)", text or "")
    if not m:
        return 0
    scale = {"B": 1 / 2**20, "KiB": 1 / 1024, "KB": 1 / 1024, "MiB": 1, "MB": 1, "GiB": 1024, "GB": 1024, "TiB": 2**20}
    return round(float(m.group(1)) * scale.get(m.group(2), 1))


def main(argv: list[str]) -> int:
    if argv == ["work"]:
        return Doctor().work()
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
