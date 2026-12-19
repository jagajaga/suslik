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
test of a patch, fails the build: an OpenClaw update is then not installed and the reason names the patch.

A touched extension's own suite is upstream's: run in one go inside a build container, some of its timing tests fail
on a busy host whatever the patches do. So a failure there is sorted before it counts (`run-tests`): the failing files
run again alone; a test that passes alone is reported as "flaky"; one that still fails runs once more on upstream's
own files (the patches taken out again); a test that fails there too is reported as "fails upstream". Every other
failure fails the build ("broken by the patches"), and so does any failure in a file a patch added or any run whose
results cannot be read. Nothing is skipped: every reported test is named in the build output and in the image
(/app/.suslik-patch-tests.txt).

    image_patches.py validate DIR [NAME...]     the rules above, for every patch in DIR/series (or the NAMEs)
    image_patches.py apply DIR SRC              apply the series to the source tree SRC (a git checkout); print
                                                one "IMAGE-PATCH <name>: <state>" line per patch, keep the states in
                                                SRC/.image-patches.json; exit 1 at the first patch that fails
    image_patches.py tests DIR SRC              write SRC/.suslik-patch-tests.json: the applied patches' tests, every
                                                touched extension's folder and upstream's copy of each changed file;
                                                print the targets, one per line
    image_patches.py run-tests PLAN             in the build (cwd: the patched source): run the plan's tests with
                                                vitest and sort the suites' failures as above; exit 1 when a patch's
                                                own test fails or a suite's failure is not upstream's
    image_patches.py states                     build output on stdin -> the patches' states as JSON
    image_patches.py dockerfile FILE            upstream's Dockerfile with no network for any RUN that can see
                                                patched source (stdout)

A patch's state at a build: applied, skipped-upstream-has-it (Suslik then proposes removing it) or failed.
Users: openclaw-browser/Dockerfile (via build.sh), selfadmin/codeprop.py (the assistant's proposals),
selfadmin/selfupdate.py (openclaw.update and its status). Stdlib only.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile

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
PLAN_FILE = ".suslik-patch-tests.json"
REPORT_FILE = os.environ.get("SUSLIK_PATCH_TESTS_REPORT", "/tmp/suslik-patch-tests-passed")
VITEST = "node_modules/.bin/vitest"
WHOLE_FILE = "(the file itself: it did not load or a hook failed)"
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
    plan = test_plan(folder, src, states)
    return plan["own"] + plan["suites"]


def test_plan(folder: str, src: str, states: list[dict]) -> dict:
    """What run-tests runs: the applied patches' own tests (any failure fails the build), the touched extensions'
    folders (failures sorted first), and upstream's copy of every file the patches changed, to sort with."""
    own = []
    for st in states:
        if st["state"] == "applied":
            for t in tests_of(folder, st["name"]):
                if not os.path.isfile(os.path.join(src, t)):
                    raise SeriesError(f"{st['name']}: its test {t} is not in the source tree after apply")
                if t not in own:
                    own.append(t)
    suites = [ext for ext in touched_extensions(src) if ext not in own]
    upstream, added = {}, []
    for path in sorted(changed(src) - {PLAN_FILE}):
        r = subprocess.run(["git", "-C", src, "show", f"HEAD:{path}"], capture_output=True, check=False)
        if r.returncode == 0:
            upstream[path] = base64.b64encode(r.stdout).decode("ascii")
        else:
            added.append(path)
    return {"own": own, "suites": suites, "upstream": upstream, "added": added}


def _vitest(vitest: str, targets: list[str], alone: bool = False) -> tuple[int, dict[str, set[str]] | None]:
    """Run vitest on TARGETS; its exit code and the failing tests by file (None when its report cannot be read)."""
    fd, report = tempfile.mkstemp(prefix="suslik-vitest-", suffix=".json")
    os.close(fd)
    os.unlink(report)
    cmd = [vitest, "run", "--retry=1", "--reporter=default", "--reporter=json", f"--outputFile.json={report}"]
    if alone:
        cmd += ["--no-file-parallelism", "--maxWorkers=1"]
    rc = subprocess.run(cmd + list(targets), check=False).returncode
    try:
        with open(report, encoding="utf-8") as f:
            data = json.load(f)
        os.unlink(report)
    except (OSError, ValueError):
        return rc, None
    failing: dict[str, set[str]] = {}
    for res in data.get("testResults") or []:
        if res.get("status") == "passed":
            continue
        name = os.path.relpath(res.get("name") or "?")
        tests = {a.get("fullName") or a.get("title") or "?" for a in res.get("assertionResults") or []
                 if a.get("status") == "failed"}
        failing[name] = tests or {WHOLE_FILE}
    if rc != 0 and not failing:
        return rc, None                                  # it failed and says nothing about what: unreadable
    return rc, failing


def _restore_upstream(plan: dict) -> None:
    """Upstream's own files in place of the patched ones; the files the patches added are taken out."""
    for path, data in plan.get("upstream", {}).items():
        with open(path, "wb") as f:
            f.write(base64.b64decode(data))
    for path in plan.get("added", []):
        if os.path.isfile(path):
            os.unlink(path)


def run_tests(plan: dict, vitest: str = VITEST, out=print) -> tuple[int, list[str]]:
    """Run the plan (cwd: the patched source). (exit code, the report lines: every test that failed and what it was
    taken for). Exit 1 when a patch's own test fails or a suite's failure is not upstream's."""
    notes: list[str] = []

    def note(line: str) -> None:
        notes.append(line)
        out(line, flush=True)

    if plan["own"]:
        rc, _ = _vitest(vitest, plan["own"])
        if rc != 0:
            note("PATCH-TESTS failed: the patches' own tests (above): " + " ".join(plan["own"]))
            return 1, notes
    if not plan["suites"]:
        return 0, notes
    rc, failing = _vitest(vitest, plan["suites"])
    if rc == 0:
        return 0, notes
    if failing is None:
        note("PATCH-TESTS failed: the touched extensions' tests failed and vitest's report cannot be read (above)")
        return 1, notes
    rc, again = _vitest(vitest, sorted(failing), alone=True)
    if again is None:
        note("PATCH-TESTS failed: the failing tests' run alone failed and its report cannot be read (above)")
        return 1, notes
    still: dict[str, set[str]] = {}
    for path, tests in sorted(failing.items()):
        now = again.get(path, set())
        for t in sorted(tests):
            if t in now or WHOLE_FILE in now:
                still.setdefault(path, set()).add(t)
            else:
                note(f"PATCH-TESTS flaky: {path} > {t}: failed in the suite's run, passed alone")
    for path, tests in again.items():                    # failing alone only: still failing
        if path not in failing:
            still.setdefault(path, set()).update(tests)
    if not still:
        return 0, notes
    added = set(plan.get("added", []))
    broken = False
    for path in sorted(p for p in still if p in added):
        for t in sorted(still.pop(path)):
            note(f"PATCH-TESTS broken by the patches: {path} > {t}: a file the patches added")
            broken = True
    if still:
        _restore_upstream(plan)
        rc, upstream = _vitest(vitest, sorted(still), alone=True)
        if upstream is None:
            note("PATCH-TESTS failed: the run on upstream's files failed and its report cannot be read (above)")
            return 1, notes
        for path, tests in sorted(still.items()):
            there = upstream.get(path, set())
            for t in sorted(tests):
                if t in there or WHOLE_FILE in there:
                    note(f"PATCH-TESTS fails upstream: {path} > {t}: fails alone on upstream's own files too")
                else:
                    note(f"PATCH-TESTS broken by the patches: {path} > {t}: fails alone, passes on upstream's files")
                    broken = True
    return (1 if broken else 0), notes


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
            plan = test_plan(rest[0], rest[1], states)
            with open(os.path.join(rest[1], PLAN_FILE), "w", encoding="utf-8") as f:
                json.dump(plan, f)
            print("\n".join(plan["own"] + plan["suites"]))
            return 0
        if cmd == "run-tests" and len(rest) == 1:
            with open(rest[0], encoding="utf-8") as f:
                plan = json.load(f)
            rc, notes = run_tests(plan)
            if rc == 0:
                with open(REPORT_FILE, "w", encoding="utf-8") as f:
                    f.write("".join(n + "\n" for n in notes) or "PATCH-TESTS passed: every test\n")
            return rc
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
