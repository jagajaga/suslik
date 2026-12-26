#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""This installation's local code changes: a declared, ordered list of patches over a public commit.

The checkout is always a commit of the public repository (HEAD is on origin's history) and its files are exactly
that commit plus the declared patches, applied in order, uncommitted. Nothing else: no local commit, no edit outside
the list. Each patch lives in the data folder, never in the checkout:

    <state>/patches/NN-slug.patch     the change (a unified diff, as `git apply` takes it)
    <state>/patches/NN-slug.json      {id, title, reason, created, proposal, state, release, detail}
    <state>/patches/NN-slug.next.patch  a reworked version for the release an update waits for (optional)
    <state>/patches/status.json       {checked, drift, waiting: {release, sha, patch, detail, rework_at?, reworked?} | null}
                                      rework_at: when he asked for a rework (epoch); reworked: the proposal kept for it

<state> is SUSLIK_PATCHES_DIR's parent, else MYBOT_STATE_DIR, else DATA_DIR/home/.local/state/suslik, else
~/.local/state/suslik. A patch's state: applied (in the code that runs), retired (the release now contains it;
recorded, no longer applied), dropped (the owner chose to update without it; applied until the next update).

    patches.py list [--json]       the list and each change's state
    patches.py check [--json]      the guard: exit 0 when HEAD is public and the files are HEAD + the list; 1 (drift)
    patches.py plan SHA [--test]   re-apply the list onto SHA in a throwaway tree: each change applies, is already
                                   in SHA (retired) or conflicts (blocked); --test runs each applying change's tests.
                                   Exit 4 when a change blocks: the update waits (status.json says which).
    patches.py dir                 where the list is kept
    patches.py paths               every path the changes on the files touch
    patches.py lift                take the list back off the files (before the checkout moves)
    patches.py lay [--release R]   put the list on the files again: retire what HEAD contains, leave dropped ones off,
                                   use a reworked version when there is one
    patches.py add FILE --title T --reason R [--proposal ID]   declare and apply a new change (self-admin)
    patches.py remove ID           take one change off the files and out of the list (an undo)
    patches.py drop ID             update without this change: it stays until the next update, then is left off
    patches.py rework ID           mark that the assistant was asked to rework it for the release that waits

Self-admin's approved code changes come here (selfadmin/codeprop.py); scripts/ship-release lifts, moves the checkout
and lays the list again, and refuses an update a change blocks; the health monitor and the apps' Settings ▸ Updates
read `check`/`list`. Stdlib only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.environ.get("MYBOT_CONFIG_DIR") or os.path.join(ROOT, "config"))
try:
    import instance_settings as settings  # noqa: E402
except ImportError:                       # a bare tree (tests): no settings
    settings = None

ID = re.compile(r"^\d{2,3}-[a-z0-9][a-z0-9-]{0,48}$")
STATES = ("applied", "retired", "dropped")


class PatchError(Exception):
    pass


def _setting(key: str) -> str:
    return (settings.get(key) if settings else "") or ""


def patches_dir() -> str:
    if os.environ.get("SUSLIK_PATCHES_DIR"):
        return os.environ["SUSLIK_PATCHES_DIR"]
    state = os.environ.get("MYBOT_STATE_DIR")
    if not state and _setting("DATA_DIR"):
        state = os.path.join(_setting("DATA_DIR"), "home", ".local", "state", "suslik")
    return os.path.join(state or os.path.expanduser("~/.local/state/suslik"), "patches")


def git(root: str, *args: str, env: dict | None = None, input: str | None = None, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", root, "-c", "core.hooksPath=/dev/null", *args], capture_output=True, text=True,
                       env={**os.environ, **(env or {})}, input=input, timeout=600, check=False)
    if check and r.returncode != 0:
        raise PatchError(f"git {' '.join(args[:2])}: {(r.stderr or r.stdout).strip()[:500]}")
    return r.stdout


def ok(root: str, *args: str, env: dict | None = None) -> bool:
    return subprocess.run(["git", "-C", root, *args], capture_output=True, env={**os.environ, **(env or {})},
                          timeout=600, check=False).returncode == 0


# ---------------------------------------------------------------------------------------------------- the list

def _read(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def entries(d: str | None = None) -> list[dict]:
    """Every declared change, in order (by its number), with `file` (and `next` when reworked)."""
    d = d or patches_dir()
    out = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    for name in names:
        if not name.endswith(".json") or name == "status.json":
            continue
        pid = name[:-5]
        meta = _read(os.path.join(d, name), {})
        if not ID.match(pid) or not isinstance(meta, dict) or not os.path.isfile(os.path.join(d, f"{pid}.patch")):
            continue
        meta = {**meta, "id": pid, "file": os.path.join(d, f"{pid}.patch")}
        if meta.get("state") not in STATES:
            meta["state"] = "applied"
        nxt = os.path.join(d, f"{pid}.next.patch")
        if os.path.isfile(nxt):
            meta["next"] = nxt
        out.append(meta)
    out.sort(key=lambda m: (int(m["id"].split("-", 1)[0]), m["id"]))
    return out


def on_files(items: list[dict]) -> list[dict]:
    """The changes that are on the files now: applied ones, and dropped ones until the next update."""
    return [m for m in items if m["state"] in ("applied", "dropped")]


def save_meta(meta: dict, d: str | None = None) -> None:
    d = d or patches_dir()
    _write(os.path.join(d, f"{meta['id']}.json"), {k: v for k, v in meta.items() if k not in ("id", "file", "next")})


def status(d: str | None = None) -> dict:
    s = _read(os.path.join(d or patches_dir(), "status.json"), {})
    return s if isinstance(s, dict) else {}


def save_status(s: dict, d: str | None = None) -> None:
    _write(os.path.join(d or patches_dir(), "status.json"), s)


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40].strip("-")
    return s or "change"


# ---------------------------------------------------------------------------------------------------- trees

def _tmp_index(root: str, base: str | None = None) -> tuple[dict, str]:
    """An index of its own (never the checkout's): a copy of the checkout's (its stat cache keeps `add -u` fast), or
    `base` read into it."""
    fd, path = tempfile.mkstemp(prefix="suslik-patches-index-")
    os.close(fd)
    env = {"GIT_INDEX_FILE": path}
    if base:
        os.remove(path)
        git(root, "read-tree", base, env=env)
    else:
        real = git(root, "rev-parse", "--git-path", "index").strip()
        real = real if os.path.isabs(real) else os.path.join(root, real)
        if os.path.isfile(real):
            shutil.copy2(real, path)        # with its time: git's check for racily clean entries depends on it
        else:
            os.remove(path)
            git(root, "read-tree", "HEAD", env=env)
    return env, path


def expected_tree(root: str, base: str, items: list[dict]) -> str:
    """The tree of `base` with these changes applied in order; PatchError when one does not apply."""
    env, path = _tmp_index(root, base)
    try:
        for m in items:
            r = subprocess.run(["git", "-C", root, "apply", "--cached", "--whitespace=nowarn", m["file"]],
                               capture_output=True, text=True, env={**os.environ, **env}, check=False)
            if r.returncode != 0:
                raise PatchError(f"{m['id']} does not apply: {r.stderr.strip()[:300]}")
        return git(root, "write-tree", env=env).strip()
    finally:
        _rm(path)


def actual_tree(root: str, items: list[dict]) -> str:
    """The tree of the files as they are: tracked files, plus the files the changes create."""
    env, path = _tmp_index(root)
    try:
        git(root, "add", "-u", env=env)
        created = []
        for m in items:
            created += [p for p in added_paths(m["file"]) if os.path.lexists(os.path.join(root, p))]
        if created:
            git(root, "add", "-f", "--", *created, env=env)
        return git(root, "write-tree", env=env).strip()
    finally:
        _rm(path)


def added_paths(patch_file: str) -> list[str]:
    out, prev = [], None
    with open(patch_file, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.startswith("+++ ") and prev and prev.startswith("--- /dev/null"):
                out.append(re.sub(r"^b/", "", line[4:].rstrip("\n").split("\t")[0]))
            prev = line
    return out


def _rm(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def public(root: str) -> bool:
    """HEAD is on the history of the public repository: a branch or a tag origin has (fetched)."""
    remote = _setting("SUSLIK_PUBLIC_REMOTE") or "origin"
    if git(root, "for-each-ref", "--count=1", "--contains", "HEAD", f"refs/remotes/{remote}/", check=False).strip():
        return True
    return False


def check(root: str = ROOT, d: str | None = None) -> dict:
    """The guard. {ok, problems: [text], paths: [changed outside the list], head}."""
    items = entries(d)
    problems, paths = [], []
    head = git(root, "rev-parse", "HEAD").strip()
    if not public(root):
        problems.append(f"the checkout is at {head[:12]}, which is on no branch of the public repository "
                        "(a local commit: make it a declared change instead)")
    try:
        want = expected_tree(root, head, on_files(items))
    except PatchError as e:
        want = None
        problems.append(f"the declared changes do not apply to {head[:12]}: {e}")
    have = actual_tree(root, items)
    if want and have != want:
        paths = [p for p in git(root, "diff", "--name-only", want, have).splitlines() if p]
        problems.append(f"{len(paths)} file(s) differ from the public code plus the declared changes: "
                        + ", ".join(paths[:8]) + (" ..." if len(paths) > 8 else ""))
    extra = [p for p in git(root, "ls-files", "--others", "--exclude-standard").splitlines()
             if p and "__pycache__/" not in p and not p.endswith(".pyc")    # Python's own cache is never code
             and not any(p in added_paths(m["file"]) for m in items)]
    if extra:
        paths += extra
        problems.append(f"{len(extra)} untracked file(s) in the checkout that no declared change adds: "
                        + ", ".join(extra[:8]) + (" ..." if len(extra) > 8 else ""))
    return {"ok": not problems, "problems": problems, "paths": paths, "head": head}


# ---------------------------------------------------------------------------------------------------- moving

def _apply_files(root: str, patch_file: str, reverse: bool = False, check_only: bool = False) -> bool:
    args = ["apply", "--whitespace=nowarn"] + (["-R"] if reverse else []) + (["--check"] if check_only else []) + [patch_file]
    return ok(root, *args)


def _onto(root: str, env: dict, f: str) -> str:
    """Applies the change `f` to the temporary index `env`, merging three ways when its context moved (git apply
    --3way: the change's own base blobs are in the repository). 'applies', 'empty' (the index already has it) or
    'conflict'; after a conflict the index is put back as it was."""
    before = git(root, "write-tree", env=env).strip()
    r = subprocess.run(["git", "-C", root, "apply", "--cached", "--3way", "--whitespace=nowarn", f], capture_output=True,
                       text=True, env={**os.environ, **env}, check=False)
    if r.returncode != 0:
        git(root, "read-tree", before, env=env)
        return "conflict"
    return "empty" if git(root, "write-tree", env=env).strip() == before else "applies"


def _results(patch_file: str) -> dict[str, str]:
    """What the change leaves at each path: {path: blob id, as its `index` line has it (it may be short)}."""
    out, path = {}, None
    with open(patch_file, encoding="utf-8", errors="replace") as f:
        for line in f:
            if m := re.match(r"^diff --git a/\S+ b/(\S+)$", line):
                path = m.group(1)
                out[path] = ""
            elif path and not out[path] and (m := re.match(r"^index [0-9a-f]+\.\.([0-9a-f]{7,})\b", line)):
                out[path] = m.group(1)
    return out


def contained(root: str, sha: str, items: list[dict]) -> set[str]:
    """The changes that went into the release one by one and were built upon there: they no longer apply to its files,
    yet it has them. The proof is the content: between HEAD and `sha`, each path of the change was exactly what this
    change, or a later one of the list on top of it, leaves there. Only commits HEAD lacks count, so a change that puts
    an older version back is never taken for one of them."""
    results = [_results(m.get("next") or m["file"]) for m in items]
    history: dict[str, set[str]] = {}

    def had(path: str, blob: str) -> bool:
        if path not in history:
            raw = git(root, "log", "--format=", "--raw", "--no-abbrev", "--no-renames", "-m", f"HEAD..{sha}", "--", path)
            history[path] = {line.split()[3] for line in raw.splitlines() if line.startswith(":")}
        return bool(blob.strip("0")) and any(b.startswith(blob) for b in history[path])

    return {m["id"] for i, m in enumerate(items)
            if results[i] and all(any(had(p, r[p]) for r in results[i:] if p in r) for p in results[i])}


def plan(root: str, sha: str, test: bool = False, d: str | None = None, runner=None) -> dict:
    """Each change against `sha`, in order, in a throwaway index (and worktree when testing): applies (merged three
    ways when its context moved) / retired (sha already has it) / blocked. {sha, changes: [{id, title, outcome,
    detail}], blocked: id | None}."""
    items = [m for m in entries(d) if m["state"] == "applied"]
    have = contained(root, sha, items)
    env, path = _tmp_index(root, sha)
    out, blocked, rebased = [], None, []
    try:
        for m in items:
            if m["id"] in have:
                out.append({"id": m["id"], "title": m.get("title", ""), "outcome": "retired",
                            "detail": "the release already contains it"})
                continue
            f = m.get("next") or m["file"]
            prev = git(root, "write-tree", env=env).strip()
            got = _onto(root, env, f)
            c = {"id": m["id"], "title": m.get("title", "")}
            if got == "empty":
                out.append({**c, "outcome": "retired", "detail": "the release already contains it"})
            elif got == "applies":
                out.append({**c, "outcome": "applies", "detail": None})
                rebased.append((m["id"], git(root, "diff", "--binary", prev, git(root, "write-tree", env=env).strip())))
            else:
                out.append({**c, "outcome": "blocked", "detail": "conflicts with the release's own changes to the same lines"})
                blocked = blocked or m["id"]
    finally:
        _rm(path)
    result = {"sha": sha, "changes": out, "blocked": blocked, "contained": sorted(have)}
    if test and not blocked and rebased:
        failed = run_tests(root, sha, rebased, runner=runner)
        if failed:
            for c in out:
                if c["id"] == failed["id"]:
                    c.update(outcome="blocked", detail=f"its tests fail on the new release: {failed['detail']}")
            result["blocked"] = failed["id"]
    return result


def tests_for(paths: list[str], tree: str) -> list[str]:
    """The test files for what a change touches (as self-admin picks them: selfadmin/codeprop.py select_tests)."""
    keys, picked = set(), []
    for p in paths:
        base = os.path.basename(p)
        if p.startswith("tests/") and base.startswith("test_") and base.endswith(".py"):
            picked.append(p)
        elif p.startswith("openclaw/skills/"):
            keys.update({p.split("/")[2].replace("-", "_"), p.split("/")[2].split("-")[0]})
        elif p.startswith("scripts/"):
            keys.add(os.path.splitext(base)[0].replace("-", "_"))
    for key in sorted(keys):
        tdir = os.path.join(tree, "tests")
        picked += sorted(f"tests/{n}" for n in (os.listdir(tdir) if os.path.isdir(tdir) else [])
                         if n.startswith(f"test_{key}") and n.endswith(".py"))
    return [t for i, t in enumerate(picked) if t not in picked[:i] and os.path.isfile(os.path.join(tree, t))]


def changed_paths(patch_file: str) -> list[str]:
    out = []
    with open(patch_file, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = re.match(r"^diff --git a/(\S+) b/(\S+)$", line)
            if m:
                out += [m.group(1), m.group(2)]
    return sorted(set(out))


def run_tests(root: str, sha: str, changes: list[tuple[str, str]], runner=None) -> dict | None:
    """The changes ((id, diff against the tree before it)) laid on `sha` in a throwaway worktree; each change's tests
    run there (python3 -m pytest, or `runner(tree, tests)` -> (ok, output)). The first change whose tests fail, as
    {id, detail}; None when all pass."""
    tmp = tempfile.mkdtemp(prefix="suslik-patches-")
    tree = os.path.join(tmp, "tree")
    try:
        git(root, "worktree", "add", "-q", "--detach", tree, sha)
        files = []
        for pid, diff in changes:
            f = os.path.join(tmp, f"{pid}.patch")
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(diff)
            files.append((pid, f))
            git(tree, "apply", "--whitespace=nowarn", f)
        for pid, f in files:
            tests = tests_for(changed_paths(f), tree)
            if not tests:
                continue
            if runner:
                passed, output = runner(tree, tests)
            else:
                r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *tests], cwd=tree,
                                   capture_output=True, text=True, timeout=1800, check=False,
                                   env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
                passed, output = r.returncode == 0, (r.stdout + r.stderr)
            if not passed:
                return {"id": pid, "detail": " ".join(output.strip().splitlines()[-2:])[:300]}
        return None
    finally:
        ok(root, "worktree", "remove", "--force", tree)
        shutil.rmtree(tmp, ignore_errors=True)


def lift(root: str = ROOT, d: str | None = None) -> list[str]:
    """Take the declared changes off the files (newest first). The files must be exactly HEAD + the list."""
    items = on_files(entries(d))
    for m in reversed(items):
        if not _apply_files(root, m["file"], reverse=True):
            raise PatchError(f"{m['id']} does not come off the files cleanly; nothing more was changed")
    for m in items:
        for p in added_paths(m["file"]):
            if os.path.lexists(os.path.join(root, p)) and not git(root, "ls-files", "--", p, check=False).strip():
                os.remove(os.path.join(root, p))
    git(root, "update-index", "-q", "--refresh", check=False)    # the files are HEAD's again; so is the stat cache
    return [m["id"] for m in items]


def lay(root: str = ROOT, release: str = "", d: str | None = None) -> dict:
    """Put the list on the files of HEAD (which must be clean): retire what HEAD already contains, leave dropped
    changes out (they become retired: the owner chose the update without them), use a reworked version when there is
    one. A change whose context moved is merged three ways and stored again as it now applies. A change that
    conflicts stops here: PatchError, with what was laid so far left on."""
    d = d or patches_dir()
    head = git(root, "rev-parse", "HEAD").strip()
    release = release or git(root, "describe", "--tags", "--always", "HEAD", check=False).strip() or head[:12]
    today = dt.date.today().isoformat()
    laid, retired = [], []
    planned = status(d).get("contained") or {}
    have = planned.get("ids", []) if planned.get("sha") == head else []     # `plan` saw it before the checkout moved
    env, path = _tmp_index(root, head)
    try:
        for m in entries(d):
            if m["state"] == "retired":
                continue
            if m["state"] == "dropped":
                m.update(state="retired", release=release, detail="left out at the update to " + release, retired=today)
                save_meta(m, d)
                retired.append(m["id"])
                continue
            f = m.get("next") or m["file"]
            prev = git(root, "write-tree", env=env).strip()
            got = "empty" if m["id"] in have else _onto(root, env, f)
            if got == "conflict":
                raise PatchError(f"{m['id']} ({m.get('title', '')}) conflicts with {release}; the files have the public "
                                 f"code plus {', '.join(laid) or 'no change'}")
            if got == "empty":
                m.update(state="retired", release=release, detail=f"contained in {release}", retired=today)
                save_meta(m, d)
                retired.append(m["id"])
                continue
            diff = git(root, "diff", "--binary", prev, git(root, "write-tree", env=env).strip())
            with open(m["file"], "w", encoding="utf-8") as fh:      # as it applies to this release
                fh.write(diff)
            if m.get("next"):
                os.remove(m["next"])
                m.pop("next")
            if not _apply_files(root, m["file"]):
                raise PatchError(f"{m['id']} merged but does not apply to the files; they are not the public code plus "
                                 f"{', '.join(laid) or 'no change'}")
            m.update(state="applied", release=None, detail=None)
            save_meta(m, d)
            laid.append(m["id"])
    finally:
        _rm(path)
    s = status(d)
    s.pop("contained", None)
    s.update(waiting=None, head=head, laid_at=int(dt.datetime.now().timestamp()))
    save_status(s, d)
    return {"laid": laid, "retired": retired}


def add(root: str, patch_file: str, title: str, reason: str, proposal: str = "", d: str | None = None) -> dict:
    """Declare a new change and apply it to the files (they must be HEAD + the list: the guard first)."""
    d = d or patches_dir()
    g = check(root, d)
    if not g["ok"]:
        raise PatchError("the code is not the public code plus the declared changes; a human has to look: "
                         + "; ".join(g["problems"]))
    if not _apply_files(root, patch_file, check_only=True):
        raise PatchError("the change does not apply to the code as it runs now")
    items = entries(d)
    n = max([int(m["id"].split("-", 1)[0]) for m in items] or [0]) + 1
    pid = f"{n:02d}-{slug(title)}"
    os.makedirs(d, mode=0o700, exist_ok=True)
    shutil.copyfile(patch_file, os.path.join(d, f"{pid}.patch"))
    meta = {"id": pid, "title": title[:200], "reason": reason[:600], "created": dt.date.today().isoformat(),
            "proposal": proposal or None, "state": "applied", "release": None, "detail": None}
    save_meta(meta, d)
    if not _apply_files(root, patch_file):
        os.remove(os.path.join(d, f"{pid}.patch"))
        os.remove(os.path.join(d, f"{pid}.json"))
        raise PatchError("the change did not apply; nothing was changed")
    return meta


def remove(root: str, pid: str, d: str | None = None) -> None:
    """Take one change off the files and out of the list (the undo of `add`). Later changes are taken off and laid
    again around it."""
    d = d or patches_dir()
    items = on_files(entries(d))
    idx = next((i for i, m in enumerate(items) if m["id"] == pid), None)
    if idx is None:
        raise PatchError(f"no declared change {pid} on the files")
    later = items[idx + 1:]
    for m in reversed(later + [items[idx]]):
        if not _apply_files(root, m["file"], reverse=True):
            raise PatchError(f"{m['id']} does not come off cleanly")
    for p in added_paths(items[idx]["file"]):
        if os.path.lexists(os.path.join(root, p)) and not git(root, "ls-files", "--", p, check=False).strip():
            os.remove(os.path.join(root, p))
    gone = os.path.join(d, "removed")
    os.makedirs(gone, exist_ok=True)
    for ext in (".patch", ".json", ".next.patch"):
        if os.path.exists(os.path.join(d, pid + ext)):
            os.replace(os.path.join(d, pid + ext), os.path.join(gone, pid + ext))
    for m in later:
        if not _apply_files(root, m["file"]):
            raise PatchError(f"{m['id']} does not apply again without {pid}")


def drop(pid: str, d: str | None = None) -> dict:
    d = d or patches_dir()
    m = next((x for x in entries(d) if x["id"] == pid), None)
    if not m:
        raise PatchError(f"no declared change {pid}")
    m.update(state="dropped", detail="left out at the next update (the owner's choice)")
    save_meta(m, d)
    s = status(d)
    if (s.get("waiting") or {}).get("patch") == pid:
        s["waiting"] = None
        save_status(s, d)
    return m


def rework(pid: str, d: str | None = None) -> dict:
    d = d or patches_dir()
    m = next((x for x in entries(d) if x["id"] == pid), None)
    if not m:
        raise PatchError(f"no declared change {pid}")
    s = status(d)
    w = s.get("waiting") or {}
    if w.get("patch") == pid:
        w["rework"] = dt.date.today().isoformat()
        w["rework_at"] = int(time.time())
        s["waiting"] = w
        save_status(s, d)
    return m


def record_waiting(result: dict, release: str, d: str | None = None) -> None:
    """After a plan: the update waits for the blocking change, or nothing waits."""
    s = status(d)
    s["contained"] = {"sha": result["sha"], "ids": result.get("contained", [])}
    if result.get("blocked"):
        c = next(c for c in result["changes"] if c["id"] == result["blocked"])
        s["waiting"] = {"release": release, "sha": result["sha"], "patch": c["id"], "detail": c["detail"],
                        "since": dt.date.today().isoformat()}
    else:
        s["waiting"] = None
    save_status(s, d)


def rework_state(waiting: dict | None) -> dict | None:
    """Where the rework he asked for stands, the same on every device: asked (the assistant works on it in its chat
    "Rework: …"; he approves what it proposes) or ready (a reworked version is kept: the update can go ahead, and the
    change reads `reworked`, no longer `blocked`). None:
    no rework asked for the change this update waits for (a new release that waits starts with none)."""
    if not waiting:
        return None
    at = waiting.get("rework_at")
    at = int(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None
    if waiting.get("reworked"):
        return {"state": "ready", "at": at}
    if at is not None or waiting.get("rework"):
        return {"state": "asked", "at": at}
    return None


def view(root: str = ROOT, d: str | None = None) -> dict:
    """`local` of the apps' Settings ▸ Updates (suslik/docs/API.md "Updates")."""
    d = d or patches_dir()
    s = status(d)
    waiting = s.get("waiting") if isinstance(s.get("waiting"), dict) else None
    rework = rework_state(waiting)
    changes = []
    for m in entries(d):
        state = m["state"]
        if waiting and waiting.get("patch") == m["id"] and state == "applied":
            # one truth: once its reworked version is kept it no longer holds the update back
            state = "reworked" if rework and rework["state"] == "ready" else "blocked"
        changes.append({"id": m["id"], "title": str(m.get("title") or m["id"])[:200], "reason": str(m.get("reason") or "")[:600],
                        "state": state, "detail": (waiting.get("detail") if state == "blocked" else m.get("detail")) or None,
                        "date": m.get("retired") if state == "retired" else m.get("created")})
    try:
        drift = not check(root, d)["ok"]
    except (PatchError, OSError, subprocess.SubprocessError):
        drift = True
    return {"changes": changes,
            "waiting": {"release": str(waiting.get("release") or "")[:40], "patch": waiting.get("patch"),
                        "detail": str(waiting.get("detail") or "")[:300], "rework": rework} if waiting else None,
            "drift": drift}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--root", default=os.environ.get("SUSLIK_ROOT") or ROOT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list"); p.add_argument("--json", action="store_true")
    p = sub.add_parser("check"); p.add_argument("--json", action="store_true")
    p = sub.add_parser("plan"); p.add_argument("sha"); p.add_argument("--test", action="store_true"); p.add_argument("--release", default="")
    sub.add_parser("lift")
    p = sub.add_parser("lay"); p.add_argument("--release", default="")
    p = sub.add_parser("add"); p.add_argument("file"); p.add_argument("--title", required=True); p.add_argument("--reason", required=True); p.add_argument("--proposal", default="")
    sub.add_parser("paths")
    sub.add_parser("dir")
    for name in ("remove", "drop", "rework"):
        p = sub.add_parser(name); p.add_argument("id")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "list":
            v = view(a.root)
            if a.json:
                print(json.dumps(v, ensure_ascii=False, indent=1))
            else:
                for c in v["changes"]:
                    print(f"{c['id']:32} {c['state']:8} {c['title']}")
                print(f"{len(v['changes'])} declared change(s)" + ("; DRIFT: run `patches.py check`" if v["drift"] else ""))
            return 0
        if a.cmd == "check":
            r = check(a.root)
            print(json.dumps(r, indent=1) if a.json else ("ok: the public code plus the declared changes" if r["ok"]
                                                        else "\n".join(["DRIFT:"] + r["problems"])))
            return 0 if r["ok"] else 1
        if a.cmd == "plan":
            r = plan(a.root, a.sha, test=a.test)
            for c in r["changes"]:
                print(f"{c['id']:32} {c['outcome']:8} {c.get('detail') or ''}".rstrip())
            record_waiting(r, a.release or a.sha[:12])
            if r["blocked"]:
                print(f"the update waits: {r['blocked']} blocks it", file=sys.stderr)
                return 4
            print(f"{len(r['changes'])} declared change(s) fit {a.sha[:12]}")
            return 0
        if a.cmd == "dir":
            print(patches_dir())
            return 0
        if a.cmd == "paths":
            for p in sorted({p for m in entries() if m["state"] in ("applied", "dropped") for p in changed_paths(m["file"])}):
                print(p)
            return 0
        if a.cmd == "lift":
            print("lifted: " + (", ".join(lift(a.root)) or "nothing"))
        elif a.cmd == "lay":
            r = lay(a.root, a.release)
            print("laid: " + (", ".join(r["laid"]) or "nothing") + "; retired: " + (", ".join(r["retired"]) or "nothing"))
        elif a.cmd == "add":
            print(json.dumps(add(a.root, a.file, a.title, a.reason, a.proposal), ensure_ascii=False))
        elif a.cmd == "remove":
            remove(a.root, a.id)
        elif a.cmd == "drop":
            drop(a.id)
        elif a.cmd == "rework":
            rework(a.id)
        return 0
    except PatchError as e:
        print(f"patches: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
