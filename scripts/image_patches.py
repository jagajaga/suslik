#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Source patches of the OpenClaw image: a layer over upstream, applied anew to every version that is built.

Upstream and third-party code is never edited in place. A source patch is a directory next to the image's
Dockerfile (openclaw-browser/patches/<name>/ on an installation that builds its own OpenClaw image), and the
file `series` in that folder lists them, one name per line, in the order they are applied:

    <name>/README.md     why, who asked and when: lines "Why: ...", "Asked by: ...", "Date: YYYY-MM-DD"
    <name>/apply.py      python3 apply.py <openclaw source root> [--check]
                           exit 0: applied (or already applied: running it twice changes nothing)
                           exit 3: upstream already has this capability; nothing was changed
                           else:   it does not apply; the first line on stderr says why ("anchor X is gone")
                         It finds its places by anchors (text), never by line numbers, and touches only the
                         source tree it is given: no network, no other path.
    <name>/tests.txt     the build-time tests, one path per line relative to the source root (vitest files that
                         apply.py puts there or that upstream has); at least one

Every build takes the source of exactly the OpenClaw version the image is built from, applies every patch in the
series in order (a new one together with the old ones, so conflicts show), then runs each applied patch's tests and
the tests of every extension the patches touched, with no network. One patch that does not apply, or one failing
test, fails the build: an OpenClaw update is then not installed and the reason names the patch.

    image_patches.py validate DIR [NAME...]     the rules above, for every patch in DIR/series (or the NAMEs)
    image_patches.py apply DIR SRC              apply the series to the source tree SRC (a git checkout); print
                                                one "IMAGE-PATCH <name>: <state>" line per patch, keep the states in
                                                SRC/.image-patches.json; exit 1 at the first patch that fails
    image_patches.py tests DIR SRC              the vitest targets: the applied patches' tests and every touched
                                                extension's folder, one per line
    image_patches.py states                     build output on stdin -> the patches' states as JSON
    image_patches.py dockerfile FILE            upstream's Dockerfile with no network for any RUN that can see
                                                patched source (stdout)

A patch's state at a build: applied, skipped-upstream-has-it (Suslik then proposes removing it) or failed.
Users: openclaw-browser/Dockerfile (via build.sh), selfadmin/codeprop.py (the assistant's proposals),
selfadmin/selfupdate.py (openclaw.update and its status). Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
UPSTREAM_HAS_IT = 3
STATES = ("applied", "skipped-upstream-has-it", "failed")
LINE = re.compile(r"IMAGE-PATCH ([a-z0-9][a-z0-9-]{0,62}): (applied|skipped-upstream-has-it|failed)(?:: (.*))?$")
LEGACY_OK = re.compile(r"patched \[([^\]]+)\] ")
LEGACY_FAILED = re.compile(r"PATCH FAILED \[([^\]]+)\] (.*)$")
README_FIELDS = (("why", re.compile(r"(?im)^\W*why\W*:\s*\S")),
                 ("who asked", re.compile(r"(?im)^\W*asked by\W*:\s*\S")),
                 ("date", re.compile(r"(?im)^\W*date\W*:\s*\d{4}-\d{2}-\d{2}\b")))
APPLY_TIMEOUT = 300
STATE_FILE = ".image-patches.json"
# What a patch may change in the source: files inside a source folder of upstream's tree (src/, <area>/<name>/src/),
# never a manifest, the lockfile, a build script or the Dockerfile, which decide what the networked build steps do.
SOURCE_DIR = "src"


def changeable(path: str) -> bool:
    parts = path.split("/")
    return SOURCE_DIR in parts[:3] and parts.index(SOURCE_DIR) in (0, 2) and len(parts) > parts.index(SOURCE_DIR) + 1 \
        and all(p and not p.startswith(".") for p in parts)


class SeriesError(Exception):
    pass


def series(folder: str) -> list[str]:
    """The patches in order. A missing series file is an empty layer."""
    path = os.path.join(folder, "series")
    if not os.path.isfile(path):
        return []
    names = []
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            if not NAME.match(line):
                raise SeriesError(f"series: {line!r} is not a patch name (lowercase letters, digits, dashes)")
            if line in names:
                raise SeriesError(f"series: {line} is listed twice")
            names.append(line)
    return names


def tests_of(folder: str, name: str) -> list[str]:
    path = os.path.join(folder, name, "tests.txt")
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith("#")]


def problems(folder: str, name: str) -> list[str]:
    """Why a patch does not meet the rules; [] when it does."""
    out = []
    here = os.path.join(folder, name)
    if not NAME.match(name):
        return [f"{name!r} is not a patch name (lowercase letters, digits, dashes)"]
    if not os.path.isdir(here):
        return [f"{name}: listed in the series but there is no folder {name}/"]
    readme = os.path.join(here, "README.md")
    if not os.path.isfile(readme):
        out.append(f"{name}: no README.md (why, who asked, the date)")
    else:
        with open(readme, encoding="utf-8") as f:
            text = f.read()
        missing = [what for what, rx in README_FIELDS if not rx.search(text)]
        if missing:
            out.append(f"{name}: README.md has no " + ", ".join(missing) +
                       " line ('Why: ...', 'Asked by: ...', 'Date: YYYY-MM-DD')")
    apply = os.path.join(here, "apply.py")
    if not os.path.isfile(apply):
        out.append(f"{name}: no apply.py (an idempotent apply by anchors that fails loudly)")
    tests = tests_of(folder, name)
    if not tests:
        out.append(f"{name}: no build-time test (tests.txt lists none)")
    for t in tests:
        parts = t.split("/")
        if t.startswith("/") or any(p in ("", ".", "..") for p in parts) or not re.search(r"\.test\.[cm]?[jt]s$", t):
            out.append(f"{name}: tests.txt: {t!r} is not a test file path inside the source tree (*.test.ts)")
    return out


def validate(folder: str, names: list[str] | None = None) -> list[str]:
    try:
        listed = series(folder)
    except SeriesError as e:
        return [str(e)]
    out = []
    for name in names or listed:
        if name not in listed:
            out.append(f"{name}: not listed in the series file")
        out += problems(folder, name)
    return out


def _first_line(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return (lines[0] if lines else "no reason given")[:300]


def changed(src: str) -> set[str]:
    r = subprocess.run(["git", "-C", src, "status", "--porcelain", "--untracked-files=all", "--no-renames"],
                       capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise SeriesError(f"{src} is not a git checkout of the source")
    return {ln[3:].strip().strip('"') for ln in r.stdout.splitlines() if ln[3:].strip() != STATE_FILE}


def apply(folder: str, src: str, python: str = sys.executable) -> list[dict]:
    """Apply the series to SRC in order. Stops at the first failure (its state is 'failed')."""
    states = []
    before = changed(src)
    for name in series(folder):
        bad = problems(folder, name)
        if bad:
            states.append({"name": name, "state": "failed", "why": bad[0]})
            break
        try:
            r = subprocess.run([python, os.path.join(folder, name, "apply.py"), src], capture_output=True, text=True,
                               timeout=APPLY_TIMEOUT, check=False, cwd=os.path.join(folder, name))
            rc, err, out = r.returncode, r.stderr, r.stdout
        except subprocess.TimeoutExpired:
            rc, err, out = 124, f"apply.py ran longer than {APPLY_TIMEOUT}s", ""
        after = changed(src)
        new = after - before
        outside = sorted(p for p in new if not changeable(p))
        before = after
        if rc == UPSTREAM_HAS_IT and new:
            states.append({"name": name, "state": "failed",
                           "why": f"it says upstream has it but changed {sorted(new)[0]}"})
            break
        if outside and rc in (0, UPSTREAM_HAS_IT):
            states.append({"name": name, "state": "failed",
                           "why": f"it changes {outside[0]}, outside the source files a patch may change"})
            break
        if rc == 0:
            states.append({"name": name, "state": "applied"})
        elif rc == UPSTREAM_HAS_IT:
            states.append({"name": name, "state": "skipped-upstream-has-it", "why": _first_line(out or err)})
        else:
            states.append({"name": name, "state": "failed", "why": _first_line(err or out)})
            break
    return states


def touched_extensions(src: str) -> list[str]:
    """extensions/<x> folders whose files the patches changed or added (SRC is a git checkout)."""
    r = subprocess.run(["git", "-C", src, "status", "--porcelain", "--untracked-files=all", "--", "extensions"],
                       capture_output=True, text=True, check=False)
    found = []
    for line in r.stdout.splitlines():
        path = line[3:].split(" -> ")[-1].strip().strip('"')
        parts = path.split("/")
        if len(parts) > 2 and parts[0] == "extensions" and NAME.match(parts[1]) and f"extensions/{parts[1]}" not in found:
            found.append(f"extensions/{parts[1]}")
    return sorted(found)


def test_targets(folder: str, src: str, states: list[dict]) -> list[str]:
    targets = []
    for st in states:
        if st["state"] == "applied":
            for t in tests_of(folder, st["name"]):
                if not os.path.isfile(os.path.join(src, t)):
                    raise SeriesError(f"{st['name']}: its test {t} is not in the source tree after apply")
                targets.append(t)
    for ext in touched_extensions(src):
        if ext not in targets:
            targets.append(ext)
    return targets


def offline_dockerfile(text: str) -> str:
    """Upstream's own Dockerfile, with every RUN that can see patched source cut off from the network: in a stage
    that copied the whole source (`COPY . .`) or another such stage's output, or is built on such a stage, from that
    point on. Installing dependencies (from upstream's lockfile and manifests, which a patch may not change) keeps
    the network; nothing a patch wrote runs with it."""
    seen: dict[str, bool] = {}
    out, tainted, name = [], False, ""
    for line in text.splitlines(keepends=True):
        m = re.match(r"(?i)^FROM\s+(\S+)(?:\s+AS\s+(\S+))?", line)
        if m:
            tainted, name = seen.get(m.group(1).lower(), False), (m.group(2) or "").lower()
        else:
            c = re.match(r"(?i)^COPY\s+(?:--from=(\S+)\s+)?(?:--\S+\s+)*(\S+)", line)
            if c and ((c.group(1) is None and re.match(r"(?i)^COPY\s+(?:--\S+\s+)*\.\s+\.\s*$", line))
                      or (c.group(1) and seen.get(c.group(1).lower(), False))):
                tainted = True
            if tainted and re.match(r"(?i)^RUN\s", line) and not re.match(r"(?i)^RUN\s+(?:--\S+\s+)*--network=", line):
                line = re.sub(r"(?i)^RUN\s+", "RUN --network=none ", line, count=1)
        if name:
            seen[name] = tainted
        out.append(line)
    return "".join(out)


def states_from_output(output: str) -> list[dict]:
    """Every patch's state as a build printed it: the source patches (IMAGE-PATCH lines) and the older exact-text
    patches of the bundle (apply-patches.mjs: 'patched [name] ...' / 'PATCH FAILED [name] ...')."""
    seen: dict[str, dict] = {}
    for raw in (output or "").splitlines():
        line = re.sub(r"^#\d+ [\d.]+ ", "", raw.strip())
        m = LINE.search(line)
        if m:
            seen[m.group(1)] = {"name": m.group(1), "state": m.group(2), **({"why": m.group(3)} if m.group(3) else {})}
            continue
        m = LEGACY_FAILED.search(line)
        if m:
            seen[m.group(1)] = {"name": m.group(1), "state": "failed", "why": m.group(2)[:300]}
            continue
        m = LEGACY_OK.search(line)
        if m and seen.get(m.group(1), {}).get("state") != "failed":
            seen[m.group(1)] = {"name": m.group(1), "state": "applied"}
    return list(seen.values())


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, rest = argv[0], argv[1:]
    try:
        if cmd == "validate" and rest:
            bad = validate(rest[0], rest[1:] or None)
            for b in bad:
                print(b, file=sys.stderr)
            return 1 if bad else 0
        if cmd == "apply" and len(rest) >= 2:
            states = apply(rest[0], rest[1])
            for st in states:
                print(f"IMAGE-PATCH {st['name']}: {st['state']}" + (f": {st['why']}" if st.get("why") else ""), flush=True)
            with open(os.path.join(rest[1], STATE_FILE), "w", encoding="utf-8") as f:
                json.dump(states, f)
            return 1 if any(st["state"] == "failed" for st in states) else 0
        if cmd == "tests" and len(rest) == 2:
            with open(os.path.join(rest[1], STATE_FILE), encoding="utf-8") as f:
                states = json.load(f)
            print("\n".join(test_targets(rest[0], rest[1], states)))
            return 0
        if cmd == "dockerfile" and len(rest) == 1:
            with open(rest[0], encoding="utf-8") as f:
                sys.stdout.write(offline_dockerfile(f.read()))
            return 0
        if cmd == "states":
            print(json.dumps(states_from_output(sys.stdin.read())))
            return 0
    except (SeriesError, OSError, ValueError) as e:
        print(f"IMAGE-PATCH series: failed: {e}", file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
