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
  code.apply    Needs the owner's approval of exactly that proposal. The change is never a
                commit: it becomes the next declared local change (scripts/patches.py, a patch
                in the data folder) and is applied to the files over the public commit; the
                host redeploys what the files belong to, checks health, and takes the change
                off again by itself when the check fails. docs/UPDATES.md "Your own changes".

The copy a proposal is made in is the code as it runs: the public commit plus the declared
changes. A rework (`replaces` a declared change that holds an update back) is made on the
release that waits instead, with the other declared changes on it, and is kept as that
change's next version for the update; nothing live changes when it is applied.

Paths: an allow-list (skills, proactive, graph-tools, scripts, docs, tests, config examples, the OpenClaw
image's patches) with a list of protected paths on top that always wins - secrets, this service, the approval
page, the socket proxy, the stack and unit files, the guard tests, the installer. A change there is
refused with a message that says a human has to make it.

Image patches (openclaw-browser/patches/, on an installation that builds its own OpenClaw image) are proposed on
their own, never together with other paths. Each source patch must meet the rules of scripts/image_patches.py
(README with why / who asked / date, an idempotent apply.py by anchors that fails loudly, a build-time test). The
copy is the image's patches as they are plus the proposal; the test is the image build itself, from the source of
exactly the OpenClaw version that runs (or the release named in `openclaw`, for a patch an update needs fixed),
with every patch applied in order and their tests and the touched extensions' tests run without network. A patch
may be changed, never deleted - unless the last build found that upstream has it (skipped-upstream-has-it).
code.apply puts the patches in place and rebuilds through the OpenClaw update (selfadmin/selfupdate.py): build,
rehearsal on a copy of the data, the switch at a quiet moment, the checks, and the old image and patches back if
anything fails.
"""
from __future__ import annotations

import fnmatch
import glob
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess

from . import imagepatch, store
from .execute import Refused, _wait_running, cap, container, layout, project, stack_problems, ANSI

IMAGE_PATCHES = "openclaw-browser/patches/"
ALLOW = ("openclaw/skills/", "proactive/", "graph-tools/", "scripts/", "docs/", "tests/", IMAGE_PATCHES)
ALLOW_GLOBS = ("config/*.example.env", "config/rules/*.example.json")
DENY: list[tuple[str, str]] = [
    ("selfadmin/", "the self-administration service"),
    ("scripts/selfadmin*", "the self-administration service"),
    ("scripts/updates/", "the upgrade procedures"),
    ("scripts/patches.py", "the list of local changes"),
    ("scripts/image_patches.py", "the rules and the runner of the image's patches"),
    ("tests/test_image_patches.py", "the tests of the image's patches"),
    ("openclaw-browser/patches/apply-patches.mjs", "the runner of the image's patches"),
    ("tests/test_patches.py", "the tests of the list of local changes"),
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
# What the tests need, locked with hashes
TEST_LOCKS = ("requirements-dev.txt", "stack/scheduler/requirements.txt")
ALWAYS_TESTS = ("tests/test_stack.py", "tests/test_jobs_manifest.py", "tests/test_selfadmin.py")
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
    return ("is outside the paths I may propose changes to (skills, proactive, graph-tools, scripts, docs, tests, "
            "config examples, the OpenClaw image's patches in openclaw-browser/patches/)")


def select_tests(paths: list[str], tree: str) -> list[str]:
    """Test files for the touched areas, plus the guard and the stack tests."""
    keys: set[str] = set()
    picked: list[str] = []
    for p in paths:
        base = os.path.basename(p)
        if base.startswith("test_") and base.endswith(".py"):
            picked.append(p)              # its own test, also one beside a skill
        if p.startswith("openclaw/skills/"):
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


def patches():
    """scripts/patches.py of the live checkout (the installation's declared local changes)."""
    spec = importlib.util.spec_from_file_location("suslik_patches", os.path.join(store.ROOT, "scripts", "patches.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fingerprint(mod) -> str:
    """What the code as it runs is made of: the public commit and the declared changes, in order."""
    h = hashlib.sha256(mod.git(store.ROOT, "rev-parse", "HEAD").strip().encode())
    for m in mod.on_files(mod.entries()):
        with open(m["file"], "rb") as f:
            h.update(m["id"].encode() + b"\0" + f.read())
    return h.hexdigest()


def _lay_in_copy(ops, mod, wt: str, skip: str = "", three_way: bool = False) -> list[str]:
    """The declared changes on the files of a proposal's copy, committed there as its base (so the proposal's own
    diff is its change alone). On a release (three_way) a change that does not fit is left out."""
    laid = []
    for m in mod.on_files(mod.entries()):
        if m["id"] == skip:
            continue
        rc, out = _git(ops, wt, "apply", "--index", "--whitespace=nowarn", *(["--3way"] if three_way else []), m["file"])
        if rc != 0:
            if three_way:
                _git(ops, wt, "reset", "-q", "--hard")
                continue
            raise Refused(f"the declared change {m['id']} does not apply to the copy; a human has to look")
        laid.append(m["id"])
    if laid:
        rc, _ = ops.host.run(["git", "-C", wt, "-c", "core.hooksPath=/dev/null", *_identity(ops), "commit", "-q", "-m",
                              "the installation's declared changes: " + ", ".join(laid)], timeout=60)
        if rc != 0:
            raise Refused("could not prepare the copy with the declared changes")
    return laid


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


def deps_dir() -> str:
    """Where the packages the tests need are: the setting, the checkout's .venv, or the service's own copy."""
    named = store.cfg("SELFADMIN_TEST_DEPS")
    if named:
        return named
    found = sorted(glob.glob(os.path.join(store.ROOT, ".venv", "lib", "python3*", "site-packages")))
    return found[-1] if found else own_deps()


def own_deps() -> str:
    """The service's own copy, one per set of locked requirements and test image."""
    h = hashlib.sha256((store.cfg("SELFADMIN_TEST_IMAGE") or scheduler_image()).encode())
    for lock in TEST_LOCKS:
        try:
            with open(os.path.join(store.ROOT, lock), "rb") as f:
                h.update(b"\0" + f.read())
        except OSError:
            return ""
    return store.spath("test-deps", h.hexdigest()[:16])


def ensure_deps(ops) -> str:
    """'' when the tests have their packages, else why not. Missing ones are installed once from the live checkout's
    hashed locks (never from a proposal), as wheels, in a container that sees only the locks and the new folder."""
    if os.path.isdir(deps_dir()):
        return ""
    target = own_deps()
    if store.cfg("SELFADMIN_TEST_DEPS") or not target:
        return "the test packages are not where SELFADMIN_TEST_DEPS says, or the checkout has no lock for them"
    shutil.rmtree(store.spath("test-deps"), ignore_errors=True)          # of older locks, or half made
    making = target + ".making"
    os.makedirs(making, mode=0o700)
    mounts, reqs = [], []
    for i, lock in enumerate(TEST_LOCKS):
        mounts += ["-v", f"{os.path.join(store.ROOT, lock)}:/locks/{i}.txt:ro"]
        reqs += ["-r", f"/locks/{i}.txt"]
    name = f"{project()}-selfadmin-test-deps"
    rc, out = ops.host.run(
        ["docker", "run", "--rm", "--network", f"{project()}_egress", "--read-only", "--cap-drop", "ALL",
         "--security-opt", "no-new-privileges:true", "--pids-limit", "256", "--memory", "1g",
         "--user", f"{os.getuid()}:{os.getgid()}", "--label", f"com.docker.compose.project={project()}",
         "--tmpfs", "/tmp:size=512m,mode=1777", "-e", "HOME=/tmp", *mounts, "-v", f"{making}:/deps", "--name", name,
         "--entrypoint", "python3", store.cfg("SELFADMIN_TEST_IMAGE") or scheduler_image(), "-m", "pip", "install", "-q",
         "--no-cache-dir", "--disable-pip-version-check", "--require-hashes", "--only-binary", ":all:",
         "--target", "/deps", *reqs], timeout=600)
    if rc != 0:
        ops.host.run(["docker", "rm", "-f", name], timeout=60)
        shutil.rmtree(making, ignore_errors=True)
        return "the test packages could not be installed: " + cap(ops.redactor.text(ANSI.sub("", out)), 600)
    os.rename(making, target)
    return ""


def sandbox_argv(tree: str, tests: list[str], skip: list[str] | None = None) -> list[str] | None:
    """The command that runs unreviewed tests: no network, read-only tree, no secrets, no
    capabilities, bounded memory, processes and time. None when there is nothing to run them
    with (then a proposal cannot be applied)."""
    deps = deps_dir()
    if not deps or not os.path.isdir(deps):
        return None
    image = store.cfg("SELFADMIN_TEST_IMAGE") or scheduler_image()             # python and git
    return ["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true", "--pids-limit", "512", "--memory", "2g", "--cpus", "2",
            "--user", f"{os.getuid()}:{os.getgid()}", "--label", f"com.docker.compose.project={project()}",
            "--tmpfs", "/tmp:size=256m,mode=1777,exec", "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "PYTHONPATH=/deps", "-v", f"{tree}:/src:ro", "-v", f"{deps}:/deps:ro", "-w", "/src",
            "--name", sandbox_name(tree), "--entrypoint", "python3", image, "-m", "pytest", "-q", "-p", "no:cacheprovider",
            *[a for t in skip or [] for a in ("--deselect", t)], *tests]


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


def _sandboxed(ops, tree: str, tests: list[str], skip: list[str] | None = None) -> tuple[int, str]:
    # The guard test compares the tree with this installation's own values; they are settings,
    # not secrets, and the assistant's container already reads them.
    live = str(store.settings.env_path())
    target = os.path.join(tree, "config", "instance.env")
    if os.path.isfile(live) and not os.path.lexists(target) and os.path.isdir(os.path.dirname(target)):
        shutil.copyfile(live, target)
    rc, out = ops.host.run(sandbox_argv(tree, tests, skip), timeout=900)
    ops.host.run(["docker", "rm", "-f", sandbox_name(tree)], timeout=60)      # gone already unless it hung
    try:
        os.remove(target)
    except OSError:
        pass
    return rc, ANSI.sub("", out)


def failing_before(ops, tree: str, tests: list[str]) -> list[str]:
    """The tests that fail on this installation's code without the proposal (e.g. over one of its own local
    changes). Read from a run of the code as it is, never from the proposal's own output."""
    base = os.path.join(os.path.dirname(tree), "base", "wt")
    try:
        if _git(ops, os.path.dirname(tree), "clone", "-q", "file://" + tree, base)[0] != 0 \
                or _git(ops, base, "checkout", "-q", "HEAD~1")[0] != 0:
            return []
        there = [t for t in tests if os.path.isfile(os.path.join(base, t))]
        rc, out = _sandboxed(ops, base, there) if there else (0, "")
        return sorted(set(re.findall(r"^FAILED (tests/\S+\.py::[^\n]*?)(?: - .*)?$", out, re.M))) if rc == 1 else []
    finally:
        shutil.rmtree(os.path.dirname(base), ignore_errors=True)


def run_tests(ops, tree: str, paths: list[str]) -> dict:
    tests = select_tests(paths, tree)
    why = "there is no test to run" if not tests else ensure_deps(ops)
    if why:
        return {"ok": False, "ran": [], "output": f"not tested ({why}); a proposal that was not tested cannot be applied"}
    rc, out = _sandboxed(ops, tree, tests)
    before = failing_before(ops, tree, tests) if rc == 1 else []
    if before:
        rc, out = _sandboxed(ops, tree, tests, before)
    res = {"ok": rc == 0, "ran": tests, "output": cap(ops.redactor.text(out), 2500)}
    if before:
        res["failed_before"] = before           # they fail without this change too: not counted against it
    return res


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
    mod = patches()
    guard = mod.check(store.ROOT)
    if not guard["ok"]:
        raise Refused("the live code is not the public code plus its declared changes; a human has to look: "
                      + "; ".join(guard["problems"])[:600])
    replaces = args.get("replaces", "")
    wanted = list(args["files"]) if "files" in args else (patch_paths(args.get("patch", "")) or [])
    image = imagepatch.touches(wanted)
    version = ""
    if image:
        imagepatch.require_alone(wanted)
        imagepatch.require_available()
        if replaces:
            raise Refused("replaces is for the declared changes of the checkout; an image patch an update needs fixed "
                          "is proposed with openclaw: <the release the update waits for>")
        version = imagepatch.check_version(ops, args.get("openclaw"))
    elif args.get("openclaw"):
        raise Refused("openclaw (the version to build against) is only for image patches (openclaw-browser/patches/)")
    waiting = (mod.status().get("waiting") or {}) if replaces else {}
    if replaces and waiting.get("patch") != replaces:
        raise Refused(f"{replaces} is not the declared change an update waits for; only that one can be reworked")
    rc, out = ops.host.run(["git", "clone", "-q", "--depth", "1", "--single-branch", "--branch", target,
                            "file://" + store.ROOT, wt], timeout=300)
    if rc != 0 or _git(ops, wt, "checkout", "-q", "-b", branch)[0] != 0:
        shutil.rmtree(wt, ignore_errors=True)
        raise Refused("could not make a copy of the live code for the proposal")
    if replaces:          # on the release that waits, not on the running code
        sha = str(waiting.get("sha") or "")
        if (not re.fullmatch(r"[0-9a-f]{40}", sha) or _git(ops, wt, "fetch", "-q", "--depth", "1", "file://" + store.ROOT, sha)[0] != 0
                or _git(ops, wt, "reset", "-q", "--hard", "FETCH_HEAD")[0] != 0):
            shutil.rmtree(wt, ignore_errors=True)
            raise Refused("could not make a copy of the release the update waits for")
    prop.update(fingerprint=fingerprint(mod), replaces=replaces or None, onto=waiting.get("sha") if replaces else None,
                reason=str(ops.current.get("reason") or "")[:600])
    try:
        _lay_in_copy(ops, mod, wt, skip=replaces, three_way=bool(replaces))
        if image:
            imagepatch.lay_live(ops, wt, _git, _identity(ops))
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
        imagepatch.require_alone([i["path"] for i in items])
        if imagepatch.touches([i["path"] for i in items]) != image:
            raise Refused("the change touches the image's patches only partly as named; send it again")
        if image:
            imagepatch.guard(ops, wt, "HEAD", items, _git)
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
        tests = imagepatch.check(ops, wt, version) if image else run_tests(ops, wt, paths)
        rc, diff = _git(ops, wt, "diff", f"{base}..{commit}")
        diff_path = os.path.join(store.panel_dir(), "diffs", f"{pid}.diff")
        fd = os.open(diff_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(diff[:DIFF_CAP] + ("\n[diff cut]\n" if len(diff) > DIFF_CAP else ""))
        prop.update(state="proposed", commit=commit, base=base, files=paths, stats=stats, added=added,
                    removed=removed, tests_ok=tests["ok"], tests_ran=tests["ran"], tests_failed_before=tests.get("failed_before", []),
                    risk=(imagepatch.risk() if image else []) + _risk_notes(items, added, removed))
        if image:
            prop.update(image=True, openclaw=version, image_fingerprint=imagepatch.fingerprint(),
                        patch_states=tests.get("patches", []))
        store.save_json(os.path.join(base_dir, "proposal.json"), prop)
    except Exception:
        cleanup(ops, pid)
        raise
    msg = (("Proposal ready (a rework of " + replaces + " for the release the update waits for). " if replaces else "Proposal ready. ")
           + "To put it in place, send code.apply with this proposal id; the owner will "
           "see this summary and the full diff and decide." if tests["ok"] else
           "The proposal was built but its tests FAILED, so it cannot be applied. Fix it and propose again.")
    return msg, {"proposal": pid, "title": args["title"], "files": stats, "diffstat": f"+{added} -{removed}",
                 "tests": tests, "risk": prop["risk"]}, None


def summary_for_owner(pid: str) -> dict | None:
    prop = load(pid)
    if not prop or prop.get("state") != "proposed":
        return None
    return {"title": prop["title"], "files": prop.get("stats", {}), "diffstat": f"+{prop.get('added', 0)} -{prop.get('removed', 0)}",
            "tests": "passed" if prop.get("tests_ok") else "FAILED", "tests_ran": prop.get("tests_ran", []), "tests_failed_before": prop.get("tests_failed_before", []),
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
    wt = os.path.join(prop_dir(pid), "wt")
    mod = patches()
    if fingerprint(mod) != prop.get("fingerprint"):
        raise Refused("the live code changed since this proposal was made (an update or another change); propose again")
    rc, tip = _git(ops, wt, "rev-parse", "HEAD")
    if rc != 0 or tip.strip() != prop["commit"]:
        raise Refused("the proposal's copy is not at the commit that was tested; propose again")
    if prop.get("image"):
        return _apply_image(ops, pid, prop, wt)
    rc, diff = _git(ops, wt, "diff", "--binary", f"{prop['base']}..{prop['commit']}")
    if rc != 0 or not diff.strip():
        raise Refused("could not read the proposal's change back")
    pfile = os.path.join(prop_dir(pid), "change.patch")
    with open(pfile, "w", encoding="utf-8") as f:
        f.write(diff)
    if prop.get("replaces"):
        # A rework: kept as the waiting change's next version; the update uses it. Nothing live changes.
        target = next((m for m in mod.entries() if m["id"] == prop["replaces"]), None)
        if not target:
            raise Refused(f"the declared change {prop['replaces']} is gone; propose again")
        shutil.copyfile(pfile, target["file"][:-len(".patch")] + ".next.patch")
        st = mod.status()
        if (st.get("waiting") or {}).get("patch") == prop["replaces"]:
            st["waiting"]["reworked"] = pid
            mod.save_status(st)
        prop["state"] = "applied"
        store.save_json(os.path.join(prop_dir(pid), "proposal.json"), prop)
        cleanup(ops, pid)
        return (f"kept as the reworked version of {prop['replaces']} for the update to "
                f"{(st.get('waiting') or {}).get('release') or 'the waiting release'}; run the update again"), \
            {"replaces": prop["replaces"], "files": prop["files"]}, None
    before = stack_problems(ops.host)
    try:
        meta = mod.add(store.ROOT, pfile, prop["title"], prop.get("reason") or prop["title"], proposal=pid)
    except mod.PatchError as e:
        raise Refused(f"the change was not applied: {e}") from e
    undo = {"kind": "code", "patch": meta["id"], "files": prop["files"], "title": prop["title"]}
    healthy = _deploy(ops, prop["files"]) and stack_problems(ops.host) <= before
    if not healthy:
        revert(ops, undo)
        prop["state"] = "reverted"
        store.save_json(os.path.join(prop_dir(pid), "proposal.json"), prop)
        cleanup(ops, pid)
        raise Refused("the change was applied, the health check failed, and it was taken off again")
    prop.update(state="applied", patch=meta["id"])
    store.save_json(os.path.join(prop_dir(pid), "proposal.json"), prop)
    cleanup(ops, pid)
    return f"applied as the local change {meta['id']}: {prop['title']}", {"patch": meta["id"], "files": prop["files"]}, undo


def _apply_image(ops, pid: str, prop: dict, wt: str):
    """The approved image patch in place, then the rebuild through the OpenClaw update; it puts the patches back
    itself when the build, the rehearsal or a check fails."""
    from . import selfupdate
    if imagepatch.fingerprint() != prop.get("image_fingerprint"):
        raise Refused("the image's patches or the running image changed since this proposal was made; propose again")
    selfupdate.require_free(ops)
    keep = os.path.join(prop_dir(pid), "patches-before")
    imagepatch.put_in_place(wt, keep)
    try:
        job = selfupdate.start_patches(ops, ops.current["id"], prop["openclaw"], keep, prop["title"])
    except Exception:
        imagepatch.restore(keep)
        raise
    prop.update(state="applied")
    store.save_json(os.path.join(prop_dir(pid), "proposal.json"), prop)
    cleanup(ops, pid)
    undo = {"kind": "code", "image": True, "keep": keep, "files": prop["files"], "title": prop["title"],
            "openclaw": prop["openclaw"]}
    return (f"The image patch is in place. The host now rebuilds OpenClaw {job['to']} with it (every patch, their "
            "tests), rehearses it on a copy of the data and switches at a moment when no turn runs; on any failure "
            "the old image and the old patches come back. openclaw.update.status shows where it is."), \
        {"image_patch": prop["files"], "openclaw": job["to"], "outcome": "started"}, undo


def revert(ops, undo: dict) -> None:
    """Takes the declared change off the files and out of the list (scripts/patches.py remove), then the same
    redeploy. An undo recorded before local changes were declared (a commit) is reverted as a commit. An image
    patch: the patches as they were come back and the image is rebuilt the same way."""
    if undo.get("image"):
        from . import selfupdate
        selfupdate.require_free(ops)
        if not os.path.isdir(undo.get("keep") or ""):
            raise Refused("the image's patches from before this change are no longer kept; a human has to look")
        now_kept = undo["keep"] + ".undo"
        shutil.rmtree(now_kept, ignore_errors=True)
        imagepatch.copy_tree(imagepatch.live(), now_kept)
        imagepatch.restore(undo["keep"])
        try:
            selfupdate.start_patches(ops, ops.current["id"], selfupdate.vstr(selfupdate.running_version(ops.host)),
                                     now_kept, "undo: " + undo.get("title", ""))
        except Exception:
            imagepatch.restore(now_kept)
            raise
        return
    if undo.get("patch"):
        mod = patches()
        try:
            mod.remove(store.ROOT, undo["patch"])
        except mod.PatchError as e:
            raise Refused(f"could not take the change {undo['patch']} off: {e}; a human has to look") from e
        _deploy(ops, undo.get("files", []))
        return
    rc, _ = ops.host.run(["git", "-C", store.ROOT, "-c", "core.hooksPath=/dev/null", *_identity(ops), "revert",
                          "--no-edit", undo["commit"]], timeout=120)
    if rc != 0:
        _git(ops, store.ROOT, "revert", "--abort")
        raise Refused(f"git could not revert {undo['commit'][:12]}; a human has to look at the live checkout")
    _deploy(ops, undo.get("files", []))
