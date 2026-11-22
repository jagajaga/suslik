# SPDX-License-Identifier: AGPL-3.0-only
"""Self-modifying code, in two steps that cannot be collapsed into one.

  code.propose  The assistant hands over a patch (or whole files). The host applies it in a
                shallow clone of the live checkout (the tip only: no history, no untracked
                files, no secrets), refuses it if it touches anything outside the allowed
                paths, commits it there and runs the tests - in a container without network,
                with the clone read-only, no secrets and no capabilities, because at this
                point the code is unreviewed text from the assistant. Nothing live changes,
                the live repository is not even written to. The result is a summary and a
                diff the owner can read in the panel.
  code.apply    Needs the owner's approval of exactly that proposal. The host fast-forwards
                the live checkout to the proposal's commit, redeploys what the files belong
                to, checks health, and reverts by itself when the check fails.

Paths: an allow-list (skills, proactive, graph-tools, scripts, docs, tests, config examples)
with a deny-list on top that always wins - secrets, this service, the approval page, the
socket proxy, the stack and unit files, the guard tests, the installer. A change there is
refused with a message that says a human has to make it.
"""
from __future__ import annotations

import fnmatch
import glob
import os
import re
import shutil
import subprocess

from . import store
from .execute import Refused, _wait_running, cap, container, layout, project, stack_problems, ANSI

ALLOW = ("openclaw/skills/", "proactive/", "graph-tools/", "scripts/", "docs/", "tests/")
ALLOW_GLOBS = ("config/*.example.env", "config/rules/*.example.json")
DENY: list[tuple[str, str]] = [
    ("selfadmin/", "the self-administration service"),
    ("scripts/selfadmin*", "the self-administration service"),
    ("scripts/updates/", "the upgrade procedures"),
    ("openclaw/skills/self-admin/", "my own self-administration instructions"),
    ("openclaw/skills/logins/", "my login and payment instructions"),
    ("scripts/logins*", "the login and payment switch"),
    ("docs/modules/logins.md", "the login and payment rules"),
    ("openclaw/skills/payments/", "my payment instructions"),
    ("secrets-panel/", "the panel and its approval page"),
    ("stack/", "the stack definition and the socket proxy"),
    ("deploy/", "the unit files"),
    ("install", "the installer"),
    ("scripts/installer.py", "the installer"),
    ("scripts/stack*", "the stack entry point"),
    ("scripts/apply-staged-secrets.py", "the secrets applier"),
    ("scripts/sync-secrets.sh", "the secrets applier"),
    ("scripts/refresh-secrets-status.py", "the secrets applier"),
    ("scripts/render-openclaw.py", "the gateway policy renderer"),
    ("scripts/deploy-panel-update.sh", "the panel deployment"),
    ("scripts/host-caddy-snippet.sh", "the auth proxy configuration"),
    ("scripts/exit-node/", "network routing"),
    ("scripts/backup*", "the backup"),
    ("scripts/notify-telegram.sh", "the host's own notification channel"),
    ("scripts/publish-export.sh", "the publishing guard"),
    ("tests/test_no_owner_literals.py", "a guard test"),
    ("tests/test_selfadmin*", "the tests of the self-administration service"),
    ("tests/test_logins*", "the tests of logins and payments"),
    ("tests/test_payments*", "the tests of payments"),
    ("tests/e2e/payments*", "the tests of payments"),
    ("tests/test_stack.py", "a guard test"),
    ("tests/test_dockerproxy.py", "a guard test"),
    ("tests/test_secrets_panel.py", "a guard test"),
    ("tests/test_jobs_manifest.py", "a guard test"),
    ("tests/test_publish_export.py", "a guard test"),
    ("tests/test_installer.py", "a guard test"),
    ("tests/conftest.py", "the test set-up"),
    ("tests/fixtures/instance.env", "the test set-up"),
    ("docs/SELF_ADMIN.md", "the description of my own limits"),
    ("docs/SECURITY.md", "the security description"),
]
ALWAYS_TESTS = ("tests/test_no_owner_literals.py", "tests/test_stack.py", "tests/test_jobs_manifest.py",
                "tests/test_selfadmin.py")
AREA_TESTS = {"proactive/": ("proactive",), "graph-tools/": ("graphtools", "vault_search", "rag_query")}
MAX_AGE_S = 24 * 3600
DIFF_CAP = 400_000


def path_verdict(path: str) -> str:
    """'' when the assistant may propose a change to this path, else the reason."""
    if (not isinstance(path, str) or not path or len(path) > 200 or path.startswith("/") or "\\" in path
            or not all(ch.isprintable() for ch in path)):
        return "is not a plain relative path"
    parts = path.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return "is not a plain relative path (no dot-files, no ..)"
    if parts[-1] in ("secrets.env", "instance.env") or parts[-1].endswith((".pem", ".key")):
        return "is a secrets or settings file: only a human can change it"
    for rule, what in DENY:
        if (rule.endswith("/") and path.startswith(rule)) or fnmatch.fnmatchcase(path, rule) \
                or (rule.endswith("*") and path.startswith(rule[:-1])):
            return f"belongs to {what}: only a human (or the coordinator) can change it"
    if path.startswith(ALLOW) or any(fnmatch.fnmatchcase(path, g) for g in ALLOW_GLOBS):
        return ""
    return "is outside the paths I may propose changes to (skills, proactive, graph-tools, scripts, docs, tests, config examples)"


def select_tests(paths: list[str], tree: str) -> list[str]:
    """Test files for the touched areas, plus the guard and the stack tests."""
    keys: set[str] = set()
    picked: list[str] = []
    for p in paths:
        base = os.path.basename(p)
        if p.startswith("tests/") and base.startswith("test_") and base.endswith(".py"):
            picked.append(p)
        elif p.startswith("openclaw/skills/"):
            keys.add(p.split("/")[2].replace("-", "_"))
            keys.add(p.split("/")[2].split("-")[0])
        elif p.startswith("scripts/"):
            keys.add(os.path.splitext(base)[0].replace("-", "_"))
        for prefix, names in AREA_TESTS.items():
            if p.startswith(prefix):
                keys.update(names)
    for key in sorted(keys):
        picked += sorted(os.path.relpath(f, tree) for f in glob.glob(os.path.join(tree, "tests", f"test_{key}*.py")))
    out = []
    for t in list(picked) + list(ALWAYS_TESTS):
        if t not in out and os.path.isfile(os.path.join(tree, t)):
            out.append(t)
    return out


def _git(ops, cwd: str, *words: str, timeout: int = 120) -> tuple[int, str]:
    return ops.host.run(["git", "-C", cwd, "-c", "core.hooksPath=/dev/null", *words], timeout=timeout)


def _identity(ops) -> list[str]:
    name = _git(ops, store.ROOT, "config", "user.name")[1].strip() or store.cfg("OWNER_NAME", "owner")
    mail = _git(ops, store.ROOT, "config", "user.email")[1].strip() \
        or (store.settings.get_list("OWNER_EMAILS") or ["owner@localhost"])[0]
    return ["-c", f"user.name={name}", "-c", f"user.email={mail}"]


def prop_dir(pid: str) -> str:
    return store.spath("proposals", pid)


def load(pid: str) -> dict | None:
    return store.load_json(os.path.join(prop_dir(pid), "proposal.json"), None)


def cleanup(ops, pid: str) -> None:
    shutil.rmtree(os.path.join(prop_dir(pid), "wt"), ignore_errors=True)
    try:
        os.remove(os.path.join(store.panel_dir(), "diffs", f"{pid}.diff"))
    except OSError:
        pass


def sweep(ops) -> None:
    """Drop proposals nobody applied within a day."""
    try:
        names = os.listdir(store.spath("proposals"))
    except OSError:
        return
    for pid in names:
        prop = load(pid)
        if prop and prop.get("state") == "proposed" and ops.now() - prop.get("created", 0) > MAX_AGE_S:
            cleanup(ops, pid)
            prop["state"] = "expired"
            store.save_json(os.path.join(prop_dir(pid), "proposal.json"), prop)
            ops.audit(pid, "host", "proposal_expired", "code.propose", prop.get("title", ""))


def scheduler_image() -> str:
    """The stack's own scheduler image under the name this installation uses (built here, or
    pulled when IMAGE_SOURCE=pull)."""
    try:
        r = subprocess.run([os.path.join(store.ROOT, "scripts", "stack"), "image-name", "scheduler"],
                           capture_output=True, text=True, timeout=30, check=False)
        name = r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        name = ""
    return name or "mybot/scheduler:latest"


def sandbox_argv(tree: str, tests: list[str]) -> list[str] | None:
    """The command that runs unreviewed tests: no network, read-only tree, no secrets, no
    capabilities, bounded memory, processes and time. None when there is nothing to run them
    with (then a proposal cannot be applied)."""
    deps = store.cfg("SELFADMIN_TEST_DEPS")
    if not deps:
        found = sorted(glob.glob(os.path.join(store.ROOT, ".venv", "lib", "python3*", "site-packages")))
        deps = found[-1] if found else ""
    if not deps or not os.path.isdir(deps):
        return None
    image = store.cfg("SELFADMIN_TEST_IMAGE") or scheduler_image()             # python and git
    return ["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true", "--pids-limit", "512", "--memory", "2g", "--cpus", "2",
            "--user", f"{os.getuid()}:{os.getgid()}", "--label", f"com.docker.compose.project={project()}",
            "--tmpfs", "/tmp:size=256m,mode=1777", "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "PYTHONPATH=/deps", "-v", f"{tree}:/src:ro", "-v", f"{deps}:/deps:ro", "-w", "/src",
            "--name", sandbox_name(tree), "--entrypoint", "python3", image, "-m", "pytest", "-q", "-p", "no:cacheprovider", *tests]


def sandbox_name(tree: str) -> str:
    return f"{project()}-selfadmin-test-{os.path.basename(os.path.dirname(tree))[:16]}"


def patch_paths(patch: str) -> list[str] | None:
    """Every path a unified diff names, or None when one is quoted (odd characters)."""
    out = []
    for line in patch.split("\n"):
        m = re.match(r"^diff --git a/(.+) b/(.+)$", line)
        found = list(m.groups()) if m else []
        m = re.match(r"^(?:---|\+\+\+) (.+?)(?:\t.*)?$", line)
        if m and m.group(1) != "/dev/null":
            found.append(re.sub(r"^[ab]/", "", m.group(1)))
        m = re.match(r"^(?:rename|copy) (?:from|to) (.+)$", line)
        if m:
            found.append(m.group(1))
        if any(p.startswith('"') for p in found) or re.match(r'^diff --git "', line):
            return None
        out += found
    return sorted(set(out))


def run_tests(ops, tree: str, paths: list[str]) -> dict:
    tests = select_tests(paths, tree)
    argv = sandbox_argv(tree, tests)
    if not tests or argv is None:
        return {"ok": False, "ran": [], "output": "no test environment on this installation; a proposal "
                                                   "that was not tested cannot be applied"}
    # The guard test compares the tree with this installation's own values; they are settings,
    # not secrets, and the assistant's container already reads them.
    live = str(store.settings.env_path())
    target = os.path.join(tree, "config", "instance.env")
    if os.path.isfile(live) and not os.path.lexists(target) and os.path.isdir(os.path.dirname(target)):
        shutil.copyfile(live, target)
    rc, out = ops.host.run(argv, timeout=900)
    ops.host.run(["docker", "rm", "-f", sandbox_name(tree)], timeout=60)      # gone already unless it hung
    try:
        os.remove(target)
    except OSError:
        pass
    return {"ok": rc == 0, "ran": tests, "output": cap(ops.redactor.text(ANSI.sub("", out)), 2500)}


def _staged(ops, wt: str) -> list[dict]:
    rc, raw = _git(ops, wt, "diff", "--cached", "--raw", "--no-renames", "-z")
    if rc != 0:
        raise Refused("could not read the change back from git")
    items, fields = [], raw.split("\0")
    i = 0
    while i + 1 < len(fields):
        meta = fields[i].split()
        if len(meta) >= 5 and meta[0].startswith(":"):
            items.append({"path": fields[i + 1], "old_mode": meta[0][1:], "new_mode": meta[1], "status": meta[4]})
        i += 2
    return items


def _risk_notes(items: list[dict], added: int, removed: int) -> list[str]:
    paths = [i["path"] for i in items]
    notes = []
    if any(p.startswith(("scripts/", "proactive/")) for p in paths):
        notes.append("changes code that host jobs run as your user, with access to your data and secrets")
    if any(p.startswith("openclaw/skills/") for p in paths):
        notes.append("changes instructions or tools the assistant itself follows")
    if any(p.startswith("graph-tools/") for p in paths):
        notes.append("the graph-tools service is rebuilt and restarted when this is applied")
    if any(p.startswith("tests/") for p in paths):
        notes.append("changes tests: check that it does not weaken a check to make itself pass")
    if any(i["status"] == "D" for i in items):
        notes.append("deletes files")
    if added + removed > 300:
        notes.append(f"large change ({added + removed} lines): read the whole diff")
    return notes or ["documentation only" if all(p.startswith("docs/") for p in paths) else "small change"]


def v_propose(ops, args):
    if store.cfg("SELFADMIN_CODE", "on") == "off":
        raise Refused("code proposals are switched off on this installation (SELFADMIN_CODE)")
    body_text = args.get("patch", "") + "".join(args.get("files", {}).values()) + args.get("summary", "")
    if any(value in body_text for value in ops.redactor.literals):
        raise Refused("the change contains a value from the secrets store; secrets never go into code")
    pid = ops.current["id"]
    base_dir, wt = prop_dir(pid), os.path.join(prop_dir(pid), "wt")
    os.makedirs(base_dir, mode=0o700, exist_ok=True)
    rc, target = _git(ops, store.ROOT, "symbolic-ref", "--short", "HEAD")
    target = target.strip()
    if rc != 0 or not re.fullmatch(r"[A-Za-z0-9._/-]{1,60}", target):
        raise Refused("the live checkout is not on a branch; a human has to look")
    branch = f"selfadmin/{pid[:16]}"
    prop = {"id": pid, "title": args["title"], "branch": branch, "target": target, "state": "failed",
            "created": int(ops.now())}
    store.save_json(os.path.join(base_dir, "proposal.json"), prop)
    rc, out = ops.host.run(["git", "clone", "-q", "--depth", "1", "--single-branch", "--branch", target,
                            "file://" + store.ROOT, wt], timeout=300)
    if rc != 0 or _git(ops, wt, "checkout", "-q", "-b", branch)[0] != 0:
        shutil.rmtree(wt, ignore_errors=True)
        raise Refused("could not make a copy of the live code for the proposal")
    try:
        if "files" in args:
            for path, content in args["files"].items():
                verdict = path_verdict(path)
                if verdict:
                    raise Refused(f"{path!r} {verdict}")
                full = os.path.join(wt, path)
                parent = os.path.dirname(full)
                os.makedirs(parent, exist_ok=True)
                inside = os.path.realpath(parent) + "/"
                if not inside.startswith(os.path.realpath(wt) + "/") or os.path.islink(full):
                    raise Refused(f"{path!r} goes through a link")
                with open(full, "w", encoding="utf-8") as f:
                    f.write(content)
                rc, _ = _git(ops, wt, "add", "--", path)
                if rc != 0:
                    raise Refused(f"git did not accept {path!r}")
        else:
            patch = args["patch"]
            if re.search(r"^(new file|old|new|deleted file) mode 1[26]0000|^GIT binary patch|^Binary files ", patch, re.M):
                raise Refused("the patch creates a link, a submodule or a binary file; only text files")
            named = patch_paths(patch)                 # before git writes anything, even in the copy
            if named is None:
                raise Refused("the patch names a path with unusual characters; only plain paths")
            for path in named:
                verdict = path_verdict(path)
                if verdict:
                    raise Refused(f"{path!r} {verdict}")
            pfile = os.path.join(base_dir, "proposal.patch")
            with open(pfile, "w", encoding="utf-8") as f:
                f.write(patch if patch.endswith("\n") else patch + "\n")
            rc, out = _git(ops, wt, "apply", "--index", "--whitespace=nowarn", pfile)
            if rc != 0:
                raise Refused("the patch does not apply to the live code as it is now:\n"
                              + cap(ops.redactor.text(out), 600))
        items = _staged(ops, wt)
        if not items:
            raise Refused("the proposal changes nothing")
        for item in items:
            verdict = path_verdict(item["path"])
            if verdict:
                raise Refused(f"{item['path']!r} {verdict}")
            if item["new_mode"] not in ("100644", "100755", "000000"):
                raise Refused(f"{item['path']!r} would not be a plain file")
        rc, numstat = _git(ops, wt, "diff", "--cached", "--numstat", "--no-renames")
        added = removed = 0
        stats = {}
        for line in numstat.splitlines():
            a, r, p = (line.split("\t") + ["", ""])[:3]
            if a == "-" or r == "-":
                raise Refused(f"{p!r} is binary; only text files")
            added, removed = added + int(a), removed + int(r)
            stats[p] = f"+{a} -{r}"
        body = (args.get("summary", "").strip() + "\n\n" if args.get("summary", "").strip() else "") + "Proposed-by: bot"
        rc, out = ops.host.run(["git", "-C", wt, "-c", "core.hooksPath=/dev/null", *_identity(ops), "commit", "-q",
                                "-m", args["title"], "-m", body], timeout=60)
        if rc != 0:
            raise Refused("git did not commit the proposal")
        commit = _git(ops, wt, "rev-parse", "HEAD")[1].strip()
        base = _git(ops, wt, "rev-parse", "HEAD~1")[1].strip()
        paths = [i["path"] for i in items]
        tests = run_tests(ops, wt, paths)
        rc, diff = _git(ops, wt, "diff", f"{base}..{commit}")
        diff_path = os.path.join(store.panel_dir(), "diffs", f"{pid}.diff")
        fd = os.open(diff_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(diff[:DIFF_CAP] + ("\n[diff cut]\n" if len(diff) > DIFF_CAP else ""))
        prop.update(state="proposed", commit=commit, base=base, files=paths, stats=stats, added=added,
                    removed=removed, tests_ok=tests["ok"], tests_ran=tests["ran"],
                    risk=_risk_notes(items, added, removed))
        store.save_json(os.path.join(base_dir, "proposal.json"), prop)
    except Exception:
        cleanup(ops, pid)
        raise
    msg = ("Proposal ready. To put it live, send code.apply with this proposal id; the owner will "
           "see this summary and the full diff and decide." if tests["ok"] else
           "The proposal was built but its tests FAILED, so it cannot be applied. Fix it and propose again.")
    return msg, {"proposal": pid, "title": args["title"], "files": stats, "diffstat": f"+{added} -{removed}",
                 "tests": tests, "risk": prop["risk"]}, None


def summary_for_owner(pid: str) -> dict | None:
    prop = load(pid)
    if not prop or prop.get("state") != "proposed":
        return None
    return {"title": prop["title"], "files": prop.get("stats", {}), "diffstat": f"+{prop.get('added', 0)} -{prop.get('removed', 0)}",
            "tests": "passed" if prop.get("tests_ok") else "FAILED", "tests_ran": prop.get("tests_ran", []),
            "risk": prop.get("risk", []), "commit": prop.get("commit", "")[:12]}


def precheck_apply(pid: str, now: float) -> dict:
    """The proposal a code.apply names, or Refused. Called before the owner is asked, too: a
    request that could never run should not reach them."""
    prop = load(pid)
    if not prop or prop.get("state") != "proposed":
        raise Refused("there is no open proposal with this id (propose first; proposals expire after a day)")
    if not prop.get("tests_ok"):
        raise Refused("this proposal's tests did not pass; it cannot be applied")
    if now - prop.get("created", 0) > MAX_AGE_S:
        raise Refused("this proposal is older than a day; propose again")
    return prop


def _deploy(ops, files: list[str]) -> bool:
    """Redeploy only what the files belong to. Skills, scripts, proactive and docs are read from
    the checkout at their next use; graph-tools is an image."""
    if not any(f.startswith("graph-tools/") for f in files):
        return True
    if layout() == "hardened":
        argv = ["docker", "exec", container("scheduler"), "scripts/stack", "up", "-d", "--build", "--no-deps", "graph-tools"]
    else:
        argv = ["docker-compose", "up", "-d", "--build", "--no-deps", "graph-tools"]
    rc, _ = ops.host.run(argv, timeout=1200)
    return rc == 0 and _wait_running(ops.host, container("graph-tools"))


def v_apply(ops, args):
    pid = args["proposal"]
    prop = precheck_apply(pid, ops.now())
    wt, target, branch = os.path.join(prop_dir(pid), "wt"), prop["target"], prop["branch"]
    rc, head = _git(ops, store.ROOT, "symbolic-ref", "--short", "HEAD")
    if rc != 0 or head.strip() != target:
        raise Refused(f"the live checkout is not on {target}; a human has to look")
    rc, dirty = _git(ops, store.ROOT, "status", "--porcelain", "--", *prop["files"])
    if rc != 0 or dirty.strip():
        raise Refused("the live checkout has uncommitted edits to the same files; a human has to look")
    base = _git(ops, store.ROOT, "rev-parse", target)[1].strip()
    if base != prop["base"]:
        rc, _ = _git(ops, wt, "fetch", "-q", "--depth", "1", "origin", target)
        rc2, _ = ops.host.run(["git", "-C", wt, "-c", "core.hooksPath=/dev/null", *_identity(ops), "rebase", "-q",
                               "--onto", "FETCH_HEAD", prop["base"]], timeout=120) if rc == 0 else (1, "")
        if rc2 != 0 or _git(ops, wt, "rev-parse", "HEAD~1")[1].strip() != base:
            _git(ops, wt, "rebase", "--abort")
            raise Refused("the live code moved and the proposal no longer applies cleanly; propose again")
        tests = run_tests(ops, wt, prop["files"])
        if not tests["ok"]:
            raise Refused("the live code moved and the proposal's tests no longer pass on it; propose again")
        prop.update(base=base, commit=_git(ops, wt, "rev-parse", "HEAD")[1].strip())
    rc, tip = _git(ops, wt, "rev-parse", "HEAD")
    if rc != 0 or tip.strip() != prop["commit"]:
        raise Refused("the proposal's branch is not at the commit that was tested; propose again")
    before = stack_problems(ops.host)
    rc, _ = _git(ops, store.ROOT, "fetch", "-q", wt, branch)
    if rc != 0 or _git(ops, store.ROOT, "rev-parse", "FETCH_HEAD")[1].strip() != prop["commit"]:
        raise Refused("could not bring the tested commit into the live repository; nothing was changed")
    rc, out = _git(ops, store.ROOT, "merge", "--ff-only", "-q", prop["commit"])
    if rc != 0:
        raise Refused("git could not fast-forward the live checkout; nothing was changed")
    undo = {"kind": "code", "commit": prop["commit"], "files": prop["files"], "title": prop["title"]}
    healthy = _deploy(ops, prop["files"]) and stack_problems(ops.host) <= before
    if not healthy:
        revert(ops, undo)
        prop["state"] = "reverted"
        store.save_json(os.path.join(prop_dir(pid), "proposal.json"), prop)
        cleanup(ops, pid)
        raise Refused("the change was merged, the health check failed, and it was reverted again")
    prop["state"] = "applied"
    store.save_json(os.path.join(prop_dir(pid), "proposal.json"), prop)
    cleanup(ops, pid)
    return f"applied as {prop['commit'][:12]}: {prop['title']}", {"commit": prop["commit"][:12], "files": prop["files"]}, undo


def revert(ops, undo: dict) -> None:
    """A revert commit (history is kept), then the same redeploy."""
    rc, _ = ops.host.run(["git", "-C", store.ROOT, "-c", "core.hooksPath=/dev/null", *_identity(ops), "revert",
                          "--no-edit", undo["commit"]], timeout=120)
    if rc != 0:
        _git(ops, store.ROOT, "revert", "--abort")
        raise Refused(f"git could not revert {undo['commit'][:12]}; a human has to look at the live checkout")
    _deploy(ops, undo.get("files", []))
