#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The stack's own images of a release, pinned by digest: `images.lock` at the top of the release
tarball (and a release asset beside it, listed in SHA256SUMS). Standard library only.

One line per image, `<name> <registry>/<namespace>/<name>@sha256:<hex>`, every line with the same
registry and namespace; `#` starts a comment. release-draft.yml writes it from the digests
images.yml pushed for a full release, scripts/release-assets.sh puts it into the tarball (whose
sha256 setup.sh carries), so a server pulls exactly the bytes the release built and scanned.

On a server whose checkout has a lock, setup (scripts/setup_boot.py) chooses IMAGE_SOURCE=pull
with the lock's registry and namespace; scripts/stack names the images <prefix>/<name>:v<VERSION>.
fetch() pulls each image by digest and tags it with that name, so nothing is pulled by a tag that
could move. If the official repository is private, try the stable package with the same digest.
An image whose pulls fail is built from the checkout instead, and the log says so. A
checkout without a lock (a pre-release, a private build, a git clone) builds as it always did.

  images_lock.py check FILE [--root DIR]   the file is a valid lock for every image DIR builds
  images_lock.py make DIGEST_DIR           a lock from images.yml's digest files (one per image:
                                           `<name> <ref>@sha256:<hex>`), checked like `check`
"""
from __future__ import annotations

import os
import re
import sys
import time
from typing import Callable, NamedTuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pins  # noqa: E402

LOCK_NAME = "images.lock"
DEFAULT_REGISTRY = "ghcr.io"
_LINE = re.compile(r"(?P<name>[a-z0-9][a-z0-9._-]*) "
                   r"(?P<registry>(?:localhost|[a-z0-9-]+(?:\.[a-z0-9-]+)+)(?::[0-9]+)?)/"
                   r"(?P<namespace>[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*)/"
                   r"(?P=name)@(?P<digest>sha256:[0-9a-f]{64})")


class Lock(NamedTuple):
    registry: str
    namespace: str
    tag: str                      # the local tag the stack names the images with: v<VERSION>
    images: dict[str, str]        # name -> sha256:<hex>

    @property
    def prefix(self) -> str:
        return f"{self.registry}/{self.namespace}"

    def ref(self, name: str) -> str:
        return f"{self.prefix}/{name}@{self.images[name]}"

    def local(self, name: str) -> str:
        return f"{self.prefix}/{name}:{self.tag}"


def parse(text: str, tag: str = "") -> Lock:
    """A lock from its text; ValueError for anything that is not one."""
    images: dict[str, str] = {}
    where: set[tuple[str, str]] = set()
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = _LINE.fullmatch(line)
        if not m:
            raise ValueError(f"{LOCK_NAME} line {n} is not `<name> <registry>/<namespace>/<name>@sha256:<hex>`")
        if m["name"] in images:
            raise ValueError(f"{LOCK_NAME} names {m['name']} twice")
        images[m["name"]] = m["digest"]
        where.add((m["registry"], m["namespace"]))
    if not images:
        raise ValueError(f"{LOCK_NAME} names no image")
    if len(where) != 1:
        raise ValueError(f"{LOCK_NAME} names more than one registry or namespace")
    (registry, namespace), = where
    return Lock(registry, namespace, tag, images)


def read(root: str) -> Lock | None:
    """The checkout's lock, None when it has none; ValueError when it has a broken one."""
    try:
        with open(os.path.join(root, LOCK_NAME), encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return None
    try:
        with open(os.path.join(root, "VERSION"), encoding="utf-8") as f:
            version = f.read().strip()
    except FileNotFoundError:
        raise ValueError(f"{LOCK_NAME} without a VERSION file") from None
    if not re.fullmatch(r"[0-9][0-9A-Za-z.+_-]*", version):
        raise ValueError("VERSION is not a version")
    return parse(text, "v" + version)


def settings(lock: Lock) -> dict[str, str]:
    """What config/instance.env says for the stack to name the lock's images (scripts/stack takes
    the tag from VERSION)."""
    return {"IMAGE_SOURCE": "pull", "IMAGE_REGISTRY": lock.registry, "IMAGE_NAMESPACE": lock.namespace}


def applies(lock: Lock | None, settings: dict[str, str]) -> bool:
    """Do these settings name the lock's images (pull, the same registry, namespace and tag)?"""
    return (lock is not None and settings.get("IMAGE_SOURCE") == "pull"
            and (settings.get("IMAGE_REGISTRY") or DEFAULT_REGISTRY) == lock.registry
            and settings.get("IMAGE_NAMESPACE") == lock.namespace
            and settings.get("IMAGE_TAG", "") in ("", lock.tag))


def own_images(root: str) -> dict[str, str]:
    """service -> the name of the stack's own image it runs (`${IMAGE_PREFIX:-mybot}/<name>:...`)."""
    out = {}
    for service, svc in pins.compose_services(root).items():
        name = pins.split(pins.defaults(svc.get("image") or ""))[0]
        if name.startswith("mybot/"):
            out[service] = name.split("/", 1)[1]
    return out


Run = Callable[[list[str]], tuple[int, str]]


def pull(ref: str, run: Run) -> tuple[str, int, str]:
    """Return the repository actually tried last, exit code and output. Only official release
    images have a second source. Never send a custom registry's digests to the public package."""
    rc, out = run(["docker", "pull", "-q", ref])
    if rc and re.fullmatch(r"ghcr\.io/jagajaga/suslik/[a-z0-9][a-z0-9._-]*@sha256:[0-9a-f]{64}", ref):
        ref = "ghcr.io/jagajaga/suslik-stable@" + ref.split("@")[1]
        rc, out = run(["docker", "pull", "-q", ref])
    return ref, rc, out


def fetch(lock: Lock, root: str, stack: str, run: Run, log: Callable[[str], None],
          services: tuple[str, ...] = (), clock: Callable[[], float] = time.time, build: bool = True) -> list[str]:
    """Get the images of `services` (default: every service the stack runs, `stack config
    --services`): an image already here is kept, the others are pulled by digest and tagged with
    the stack's name for them. What cannot be pulled (or is not in the lock) is built from the
    checkout, logged as such. Returns the names that were built; raises RuntimeError when the
    build fails too. build=False (an update, scripts/update_release.py: a server never builds) raises
    RuntimeError naming what could not be pulled instead of building it."""
    mine = own_images(root)
    if not services:
        rc, out = run([stack, "config", "--services"])
        if rc != 0:
            raise RuntimeError(f"`stack config --services` failed (exit {rc})")
        services = tuple(out.split())
    names = sorted({mine[s] for s in services if s in mine})
    failed: dict[str, str] = {}
    first_reason = ""                    # the registry's own words for the first failed pull, for the message
    for name in names:
        if name not in lock.images:
            failed[name] = f"{LOCK_NAME} has no {name}"
            continue
        local = lock.local(name)
        if run(["docker", "image", "inspect", "--format", "{{.Id}}", local])[0] == 0:
            log(f"images: {name} is already here ({local})")
            continue
        started = clock()
        ref, rc, out = pull(lock.ref(name), run)
        if ref != lock.ref(name):
            log(f"images: could not pull {lock.ref(name)}, tried {ref}")
        if rc == 0:
            rc, out = run(["docker", "tag", ref, local])
        took = int(clock() - started)
        if rc == 0:
            log(f"images: pulled {ref} in {took} s")
        else:
            tail = (out or "").strip().splitlines()[-1:] or [""]
            failed[name] = f"the pull of {lock.ref(name)} failed (exit {rc} after {took} s): {tail[0][:300]}"
            first_reason = first_reason or tail[0].rsplit(": ", 1)[-1].strip()[:120]
    if not failed:
        return []
    if not build:
        for name, why in failed.items():
            log(f"images: {why}")
        why = f" ({first_reason})" if first_reason else ""
        raise RuntimeError(f"could not download {', '.join(sorted(failed))}{why}")
    for name, why in failed.items():
        log(f"images: FALLBACK TO BUILDING {name}: {why}")
    targets = sorted(s for s in services if mine.get(s) in failed)
    started = clock()
    rc, out = run([stack, "build", *targets])
    log(f"$ {stack} build {' '.join(targets)}\n{(out or '').strip()}\nexit {rc} after {int(clock() - started)} s")
    if rc != 0:
        # Said in the apps (the connector, which cannot build): the pull's reason first, not only the build's.
        # A fresh install of v1.0.0-rc2 showed "building graph-ui, … after the pull failed (exit 1)" for a
        # registry that had answered "unauthorized".
        why = f" ({first_reason})" if first_reason else ""
        raise RuntimeError(f"could not download {', '.join(sorted(failed))}{why}, and building them here failed (exit {rc})")
    log(f"images: built {', '.join(sorted(failed))} from this checkout instead of pulling")
    return sorted(failed)


# ---------------------------------------------------------------- release side

def check(text: str, root: str) -> Lock:
    """A lock that names exactly the images `root` builds (scripts/pins.py images)."""
    lock = parse(text)
    want = {i["name"] for i in pins.build_matrix(root)}
    if set(lock.images) != want:
        missing, extra = sorted(want - set(lock.images)), sorted(set(lock.images) - want)
        raise ValueError(f"{LOCK_NAME} does not name the images this tree builds"
                         + (f"; missing: {' '.join(missing)}" if missing else "")
                         + (f"; not built here: {' '.join(extra)}" if extra else ""))
    return lock


def make(digest_dir: str) -> str:
    lines = []
    for f in sorted(os.listdir(digest_dir)):
        with open(os.path.join(digest_dir, f), encoding="utf-8") as fh:
            lines += [ln.strip() for ln in fh if ln.strip()]
    return "".join(f"{ln}\n" for ln in sorted(lines))


def main(argv: list[str]) -> int:
    root = os.path.dirname(HERE)
    if "--root" in argv:
        i = argv.index("--root")
        root, argv = argv[i + 1], argv[:i] + argv[i + 2:]
    try:
        if len(argv) == 2 and argv[0] == "check":
            with open(argv[1], encoding="utf-8") as f:
                lock = check(f.read(), root)
            print(f"{LOCK_NAME}: {len(lock.images)} images in {lock.prefix}, pinned by digest")
            return 0
        if len(argv) == 2 and argv[0] == "make":
            text = make(argv[1])
            check(text, root)
            sys.stdout.write("# The stack's own images of this release, pulled by digest (scripts/images_lock.py).\n" + text)
            return 0
    except (OSError, ValueError) as e:
        print(f"images_lock: {e}", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
