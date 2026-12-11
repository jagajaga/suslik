# SPDX-License-Identifier: AGPL-3.0-only
"""The OpenClaw image's patches as the assistant's code proposals (selfadmin/codeprop.py).

An installation that builds its own OpenClaw image keeps the patches of that image next to its Dockerfile, in
openclaw-browser/patches/ (outside the public tree; scripts/image_patches.py says what a source patch is). They are
a layer over upstream: upstream's code is never edited in place, every build applies them again.

  propose   the copy gets the patches as they run, then the proposal; the guard below; then the test, which is
            the image build up to the tests (openclaw-browser/build.sh with BUILD_TARGET=patched; on the hardened
            layout on the build machine, selfadmin/remotebuild.py): the source of
            exactly the OpenClaw version that runs (or the newer release a fix is meant for), every patch in order,
            each applied patch's tests and the tests of the extensions they touch, with no network.
  apply     after the owner's approval: the patches folder is replaced with the proposal's (the one before is kept)
            and the OpenClaw update (selfadmin/selfupdate.py) rebuilds and switches: rehearsal on a copy of the
            data, a quiet moment, the checks, and on any failure the old image and the old patches come back.
  undo      the kept folder comes back and the same rebuild runs.

The guard: a patch may be changed, never deleted, unless the last build found that upstream has it
(skipped-upstream-has-it); then the assistant proposes taking it out of the series and deleting its folder.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shutil
import time

from . import store
from .execute import ANSI, Refused, cap, layout

PREFIX = "openclaw-browser/patches/"
CHECK_TIMEOUT = 3 * 3600
VERSION = re.compile(r"^\d{4}\.\d{1,2}\.\d{1,3}$")


def live() -> str:
    return os.path.join(store.ROOT, "openclaw-browser", "patches")


def rules():
    """scripts/image_patches.py of the live checkout."""
    spec = importlib.util.spec_from_file_location("suslik_image_patches",
                                                  os.path.join(store.ROOT, "scripts", "image_patches.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def touches(paths: list[str]) -> bool:
    return any(p.startswith(PREFIX) for p in paths)


def require_alone(paths: list[str]) -> None:
    if touches(paths) and not all(p.startswith(PREFIX) for p in paths):
        raise Refused("an image patch is proposed on its own: send the changes outside openclaw-browser/patches/ "
                      "as a separate proposal")


def require_available() -> None:
    if not os.path.isdir(live()) or not os.path.isfile(os.path.join(store.ROOT, "openclaw-browser", "build.sh")):
        raise Refused("this installation does not build its own OpenClaw image (no openclaw-browser/), so there are "
                      "no image patches to change here")


def _skip(name: str) -> bool:
    return name.startswith(".") or "~" in name or ".bak-" in name or name.endswith((".orig", ".rej", ".pyc")) \
        or name == "__pycache__"


def _files(root: str) -> list[str]:
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if not _skip(x) and not os.path.islink(os.path.join(d, x)))
        for f in sorted(files):
            full = os.path.join(d, f)
            if not _skip(f) and os.path.isfile(full) and not os.path.islink(full):
                out.append(os.path.relpath(full, root))
    return out


def copy_tree(src: str, dst: str) -> None:
    """The patches without editor and backup leftovers, links or anything that is not a plain file."""
    for rel in _files(src):
        os.makedirs(os.path.dirname(os.path.join(dst, rel)), exist_ok=True)
        shutil.copyfile(os.path.join(src, rel), os.path.join(dst, rel))
        shutil.copymode(os.path.join(src, rel), os.path.join(dst, rel))


def fingerprint() -> str:
    """What the running image is made of on our side: the patches and the image setting."""
    from . import selfupdate
    h = hashlib.sha256(selfupdate.env_get("OPENCLAW_IMAGE").encode() + b"\0")
    for rel in _files(live()):
        with open(os.path.join(live(), rel), "rb") as f:
            h.update(rel.encode() + b"\0" + hashlib.sha256(f.read()).digest())
    return h.hexdigest()


def lay_live(ops, wt: str, git, identity) -> None:
    """The patches as they run, committed in the proposal's copy as part of its base."""
    dst = os.path.join(wt, "openclaw-browser", "patches")
    shutil.rmtree(dst, ignore_errors=True)
    copy_tree(live(), dst)
    rc, _ = git(ops, wt, "add", "-f", "--", "openclaw-browser/patches")
    if rc != 0:
        raise Refused("could not prepare the copy with the image's patches")
    rc, _ = ops.host.run(["git", "-C", wt, "-c", "core.hooksPath=/dev/null", *identity, "commit", "-q", "--allow-empty",
                          "-m", "the OpenClaw image's patches as they run"], timeout=60)
    if rc != 0:
        raise Refused("could not prepare the copy with the image's patches")


def last_build() -> dict:
    from . import selfupdate
    return store.load_json(selfupdate.udir("patches.json"), {})


def upstream_has(name: str) -> bool:
    return any(p.get("name") == name and p.get("state") == "skipped-upstream-has-it"
               for p in last_build().get("patches") or [])


def guard(ops, wt: str, base: str, items: list[dict], git) -> list[str]:
    """Refuse a deletion (unless upstream has the patch) and a patch that breaks the rules. Returns the source
    patches the proposal touches."""
    mod = rules()
    folder = os.path.join(wt, "openclaw-browser", "patches")
    rc, before = git(ops, wt, "show", f"{base}:openclaw-browser/patches/series")
    try:
        old_series = [ln.split("#", 1)[0].strip() for ln in before.splitlines()] if rc == 0 else []
        old_series = [n for n in old_series if n]
        new_series = mod.series(folder)
    except mod.SeriesError as e:
        raise Refused(f"openclaw-browser/patches/series: {e}") from e
    dropped = [n for n in old_series if n not in new_series]
    for name in dropped:
        if not upstream_has(name):
            raise Refused(f"the patch {name} would be taken out of the series. I may change an image patch, never "
                          "remove one - unless the last build found that upstream has it (skipped-upstream-has-it)")
    names = []
    for item in items:
        rel = item["path"][len(PREFIX):]
        parts = rel.split("/")
        if item["status"] == "D":
            if len(parts) < 2 or parts[0] not in dropped or os.path.exists(os.path.join(folder, parts[0])):
                raise Refused(f"{item['path']!r} would be deleted. I may change an image patch, never delete one - "
                              "unless upstream has it, and then the whole folder goes and the series no longer lists it")
            continue
        if len(parts) >= 2 and parts[0] not in names:
            names.append(parts[0])
    bad = mod.validate(folder, names) if names else mod.validate(folder)
    if bad:
        raise Refused("the image patch does not meet the rules: " + "; ".join(bad)[:900])
    return names


def check(ops, wt: str, version: str) -> dict:
    """The image build up to the tests, on the proposal's patches, for OpenClaw `version`. No network once a patch
    runs (build.sh: the steps that run patch code are RUN --network=none)."""
    mod = rules()
    if layout() == "hardened":                  # never built on this server: the build machine does it
        from . import remotebuild
        rid = "check-" + os.path.basename(os.path.dirname(wt))[:24]
        remotebuild.require_worker(time.time())
        remotebuild.request(rid, "check", version, patches=os.path.join(wt, "openclaw-browser", "patches"))
        got = remotebuild.wait(rid, time.sleep, CHECK_TIMEOUT)
        rc, out = (0 if got["ok"] else 1), got["output"]
        return _check_result(ops, mod, rc, out, version)
    tag = "mybot/openclaw-patch-check:" + os.path.basename(os.path.dirname(wt))[:16]
    argv = ["env", f"PATCHES_DIR={os.path.join(wt, 'openclaw-browser', 'patches')}", "BUILD_TARGET=patched",
            f"OPENCLAW_FROM=ghcr.io/openclaw/openclaw:{version}", f"OPENCLAW_IMAGE={tag}",
            os.path.join(store.ROOT, "openclaw-browser", "build.sh")]
    rc, out = ops.host.run(argv, timeout=CHECK_TIMEOUT)
    ops.host.run(["docker", "rmi", "-f", tag], timeout=120)
    return _check_result(ops, mod, rc, out, version)


def _check_result(ops, mod, rc: int, out: str, version: str) -> dict:
    text = ANSI.sub("", out or "")
    states = mod.states_from_output(text)
    tail = "\n".join(ln for ln in text.splitlines()[-60:] if ln.strip())
    return {"ok": rc == 0, "ran": ["image build " + version + ": every patch in order, their tests and the touched "
                                   "extensions' tests"], "patches": states,
            "output": cap(ops.redactor.text(tail), 2500)}


def put_in_place(wt: str, keep: str) -> None:
    """The proposal's patches become the live ones; the live ones are kept in `keep` for the way back."""
    shutil.rmtree(keep, ignore_errors=True)
    copy_tree(live(), keep)
    restore(os.path.join(wt, "openclaw-browser", "patches"))


def restore(src: str) -> None:
    """Make the live patches folder exactly `src` (backup leftovers in it stay where they are)."""
    target = live()
    for rel in _files(target):
        if not os.path.isfile(os.path.join(src, rel)):
            os.remove(os.path.join(target, rel))
    copy_tree(src, target)
    for d, dirs, files in os.walk(target, topdown=False):
        if d != target and not os.listdir(d):
            os.rmdir(d)


def risk() -> list[str]:
    return ["changes the OpenClaw image: code that runs inside the gateway with everything it can reach (Telegram, "
            "the model, your data); applying it rebuilds the image and restarts the gateway at a quiet moment",
            "read apply.py and the patch's source: the tests passing says nothing about intent"]


def check_version(ops, requested: str | None) -> str:
    """The OpenClaw version a proposal is built against: the running one, or a newer stable release an update
    waits for."""
    from . import selfupdate
    running = selfupdate.running_version(ops.host)
    if not running:
        raise Refused("the gateway does not answer with its version, so I cannot tell which OpenClaw to build against")
    if not requested:
        return selfupdate.vstr(running)
    if not VERSION.match(requested):
        raise Refused(f"{requested!r} is not an OpenClaw version")
    target = selfupdate.parse_version(requested)
    if target < running or target not in {tuple(v) for v in selfupdate.stable_versions()}:
        raise Refused(f"{requested} is not a stable OpenClaw release at or after the one that runs "
                      f"({selfupdate.vstr(running)})")
    return requested
