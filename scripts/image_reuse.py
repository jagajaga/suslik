#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Reuse an image an earlier release already built, scanned and pushed, when nothing it is built from changed.
Standard library only.

images.yml keys every image of the stack by one hash of what it is built from (input_hash): its build context
(every file git knows under it: path, mode and bytes, so its Dockerfile and .dockerignore too), the Dockerfile's
path, its build arguments (the pinned base images among them; the Dockerfile's own FROM lines are in its bytes),
the platforms it is built for, and the recipe that builds, labels and scans it (RECIPE). A release that publishes
images carries `images.inputs` beside `images.lock`, one line per image:

    <name> <input sha256> <when the digest was built, unix seconds>

An upstream or experimental build (images.yml with `cached`) reads the newest published release of its kind
whose SHA256SUMS lists both files, and reuses an image's digest, without building it, only when all of these
hold: the image's input hash is the one recorded there, that release's images.lock names it in the same
registry and namespace, the digest was built less than MAX_AGE_DAYS ago (so its Debian packages are never
older than that: a reused digest is rebuilt from the cache the nightly from-scratch build refreshes), and the
registry still serves it. Every other image is built, scanned and pushed as before. A release by hand reuses
nothing (images.yml builds it from scratch) but still writes images.inputs, so the next upstream build can
reuse its digests.

  image_reuse.py inputs --platforms P            JSON {name: input hash} of every image this tree builds
  image_reuse.py plan --platforms P --image-prefix REGISTRY/NAMESPACE [--previous DIR] [--digests DIR]
                 [--inputs FILE] [--now UNIX]
      prints the build matrix (scripts/pins.py images, less the reused images) as JSON. DIR of --previous holds
      the earlier release's images.lock and images.inputs (already checked against its SHA256SUMS). --digests
      gets one file per reused image, `<name> <ref>@sha256:<hex>`, as images.yml's build job writes them;
      --inputs gets this build's images.inputs (a reused image keeps the time it was built).
  image_reuse.py check INPUTS LOCK               INPUTS is an images.inputs for exactly the images of LOCK
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from typing import Callable, NamedTuple

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import images_lock  # noqa: E402
import pins  # noqa: E402

ROOT = os.path.dirname(HERE)
INPUTS_NAME = "images.inputs"
# Version of the hash below: a change to what it covers changes this, so nothing hashed the old way is reused.
FORMAT = "suslik-image-inputs-1"
# What builds, labels and scans an image besides its context and arguments: a change to any of them builds every
# image again (images.yml's labels, platforms, provenance; the scan and its gate).
RECIPE = (".github/workflows/images.yml", "scripts/ci-image-scan.sh", "scripts/ci-scan-gate.py")
MAX_AGE_DAYS = 7
SKIP_NAMES = {".git", "__pycache__", "node_modules"}
_LINE = re.compile(r"(?P<name>[a-z0-9][a-z0-9._-]*) (?P<hash>[0-9a-f]{64}) (?P<built>[0-9]{9,11})")


class Recorded(NamedTuple):
    hash: str
    built: int


# ------------------------------------------------------------------------------------------------- the hash

def context_files(root: str, context: str) -> list[str]:
    """The files of a build context, relative to root, sorted: what git tracks or would track there (a CI
    checkout holds nothing else). Without git, every file but SKIP_NAMES."""
    try:
        out = subprocess.run(["git", "-C", root, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                              "--", context], capture_output=True, check=True).stdout.decode()
        names = sorted({n for n in out.split("\0") if n})
        if names:
            return [n for n in names if os.path.lexists(os.path.join(root, n))]
    except (OSError, subprocess.CalledProcessError):
        pass
    found = []
    for d, dirs, files in os.walk(os.path.join(root, context)):
        dirs[:] = [x for x in dirs if x not in SKIP_NAMES]
        found += [os.path.relpath(os.path.join(d, f), root) for f in files]
    return sorted(found)


def _file(h, root: str, rel: str) -> None:
    path = os.path.join(root, rel)
    h.update(b"F\0" + rel.encode() + b"\0")
    if os.path.islink(path):
        h.update(b"L\0" + os.readlink(path).encode() + b"\0")
        return
    h.update(b"X\0" if os.access(path, os.X_OK) else b"R\0")
    with open(path, "rb") as f:
        data = f.read()
    h.update(str(len(data)).encode() + b"\0" + data)


def input_hash(item: dict, platforms: str, root: str = ROOT) -> str:
    """sha256 over everything the image `item` (an entry of pins.build_matrix) is built from."""
    h = hashlib.sha256()
    head = {"format": FORMAT, "name": item["name"], "context": item["context"], "dockerfile": item["dockerfile"],
            "args": dict(sorted(item["args"].items())), "platforms": ",".join(sorted(platforms.split(",")))}
    h.update(json.dumps(head, sort_keys=True).encode() + b"\0")
    for rel in RECIPE:
        if os.path.exists(os.path.join(root, rel)):
            _file(h, root, rel)
    h.update(b"C\0")
    for rel in context_files(root, item["context"]):
        _file(h, root, rel)
    return h.hexdigest()


def inputs(platforms: str, root: str = ROOT) -> dict[str, str]:
    return {i["name"]: input_hash(i, platforms, root) for i in pins.build_matrix(root)}


# ------------------------------------------------------------------------------------------- images.inputs

def parse_inputs(text: str) -> dict[str, Recorded]:
    out: dict[str, Recorded] = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = _LINE.fullmatch(line)
        if not m:
            raise ValueError(f"{INPUTS_NAME} line {n} is not `<name> <sha256> <unix time>`")
        if m["name"] in out:
            raise ValueError(f"{INPUTS_NAME} names {m['name']} twice")
        out[m["name"]] = Recorded(m["hash"], int(m["built"]))
    if not out:
        raise ValueError(f"{INPUTS_NAME} names no image")
    return out


def render_inputs(record: dict[str, Recorded]) -> str:
    return ("# What each image of this release is built from (scripts/image_reuse.py): <name> <input sha256> "
            "<built, unix seconds>\n" + "".join(f"{n} {r.hash} {r.built}\n" for n, r in sorted(record.items())))


def check(inputs_text: str, lock_text: str) -> None:
    names, lock = set(parse_inputs(inputs_text)), images_lock.parse(lock_text)
    if names != set(lock.images):
        raise ValueError(f"{INPUTS_NAME} and {images_lock.LOCK_NAME} name different images: "
                         f"{' '.join(sorted(names ^ set(lock.images)))}")


# ------------------------------------------------------------------------------------------------ the plan

class Plan(NamedTuple):
    build: list[str]                  # names to build, scan and push
    reuse: dict[str, str]             # name -> <ref>@sha256:<hex> of the earlier release
    record: dict[str, Recorded]       # this build's images.inputs
    why: dict[str, str]               # name -> why it is built (or "reused from ...")


def decide(current: dict[str, str], prefix: str, now: int, previous_lock: images_lock.Lock | None = None,
           previous_inputs: dict[str, Recorded] | None = None, exists: Callable[[str], bool] = lambda ref: True,
           max_age_days: int = MAX_AGE_DAYS) -> Plan:
    """Which images to build and which to reuse; pure but for `exists` (does the registry still serve a ref)."""
    build, reuse, record, why = [], {}, {}, {}
    for name, h in sorted(current.items()):
        old = (previous_inputs or {}).get(name)
        reason = ""
        if previous_lock is None or previous_inputs is None:
            reason = "no earlier release to reuse from"
        elif previous_lock.prefix != prefix:
            reason = f"the earlier release's images are in {previous_lock.prefix}, not {prefix}"
        elif old is None or name not in previous_lock.images:
            reason = "new: not in the earlier release"
        elif old.hash != h:
            reason = "changed"
        elif now - old.built > max_age_days * 86400:
            reason = f"built more than {max_age_days} days ago"
        elif old.built > now + 3600:
            reason = "built in the future"
        elif not exists(previous_lock.ref(name)):
            reason = "the registry no longer serves its digest"
        if reason:
            build.append(name)
            record[name] = Recorded(h, now)
            why[name] = reason
        else:
            reuse[name] = previous_lock.ref(name)
            record[name] = old
            why[name] = "unchanged: reused"
    return Plan(build, reuse, record, why)


def registry_has(ref: str, attempts: int = 3) -> bool:
    """Whether the registry serves `ref` (by digest), asked with the job's own Docker login."""
    for n in range(attempts):
        try:
            r = subprocess.run(["docker", "buildx", "imagetools", "inspect", "--raw", ref], capture_output=True,
                               timeout=90)
            if r.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
        if n < attempts - 1:
            time.sleep(5 * (n + 1))
    return False


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("cmd")
    p.add_argument("args", nargs="*")
    p.add_argument("--platforms", default="linux/amd64,linux/arm64")
    p.add_argument("--image-prefix", default="")
    p.add_argument("--previous", default="")
    p.add_argument("--digests", default="")
    p.add_argument("--inputs", default="")
    p.add_argument("--now", type=int, default=0)
    p.add_argument("--root", default=ROOT)
    try:
        a = p.parse_args(argv)
    except SystemExit:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        if a.cmd == "inputs" and not a.args:
            print(json.dumps(inputs(a.platforms, a.root), sort_keys=True))
            return 0
        if a.cmd == "check" and len(a.args) == 2:
            with open(a.args[0], encoding="utf-8") as f, open(a.args[1], encoding="utf-8") as g:
                check(f.read(), g.read())
            print(f"{INPUTS_NAME}: one input hash per image of {images_lock.LOCK_NAME}")
            return 0
        if a.cmd == "plan" and not a.args and a.image_prefix:
            matrix = pins.build_matrix(a.root)
            current = {i["name"]: input_hash(i, a.platforms, a.root) for i in matrix}
            lock = record = None
            if a.previous:
                with open(os.path.join(a.previous, images_lock.LOCK_NAME), encoding="utf-8") as f:
                    lock = images_lock.parse(f.read())
                with open(os.path.join(a.previous, INPUTS_NAME), encoding="utf-8") as f:
                    record = parse_inputs(f.read())
            plan = decide(current, a.image_prefix, a.now or int(time.time()), lock, record, registry_has)
            if a.digests:
                os.makedirs(a.digests, exist_ok=True)
                for name, ref in plan.reuse.items():
                    with open(os.path.join(a.digests, name), "w", encoding="utf-8") as f:
                        f.write(f"{name} {ref}\n")
            if a.inputs:
                with open(a.inputs, "w", encoding="utf-8") as f:
                    f.write(render_inputs(plan.record))
            for name in sorted(plan.why):
                print(f"{name}: {plan.why[name]}", file=sys.stderr)
            print(json.dumps([i for i in matrix if i["name"] in plan.build]))
            return 0
    except (OSError, ValueError) as e:
        print(f"image_reuse: {e}", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
