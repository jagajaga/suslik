#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Decide which jobs of a pull request's CI run need to run (.github/workflows/test.yml).

    ci-changes.py --event EVENT [--tier fast|full [--fast-since SHA --pr-head SHA]] [--base SHA] [--push-base SHA] [--head SHA] [--summary FILE]

Prints `key=value` lines for $GITHUB_OUTPUT:

    pythons    JSON list of the Python versions the unit tests run on
    shards     JSON list of the PYTEST_SHARD values ("i/n") each version is split into (tests/conftest.py);
               empty when no Python test reads what the pull request changed (the unit job is skipped)
    pytests    the test files the unit job runs, space-separated: empty for all of them; a pull request that
               changes only docs runs those that read a changed doc (DOCS_TESTS), in one job
    gateway    true/false   suslik/ gateway suite (suslik.yml)
    meetings   true/false   suslik/meetings suite (suslik.yml)
    compose    true/false   `make compose`
    go         true/false   `make go`
    setup      true/false   the setup page and its gate (setup.yml)
    harness    true/false   the setup-e2e harness's own tests (test.yml's harness job)
    site       true/false   the landing page (site/): its tests, its build, and a look at it in Chromium (test.yml's site job)
    visual     the setup page's screens the browsers job pictures (setup.yml): "all", or the screens a
               pull request's changes can move, plus the smoke screens (VISUAL_SMOKE); see VISUAL_SCREENS
    install    true/false   the from-scratch install test, quick profile (install.yml)
    isolation  true/false   the front desk's isolation, live (tests/test_circles_isolation_live.py, test.yml's isolation job)
    federation true/false   the federation/ workspace: clippy and tests, RFC 9420 vectors, two Susliks end to end (federation.yml)
    images     JSON list of build-matrix entries (scripts/pins.py images) to build and scan

A fast-tier run (`--tier fast`: a push to a pull request; test.yml) keeps the plan's quick part only: lint, the
guards and gitleaks (not decided here), and the unit tests of the changed paths (fast_tests) on the newest Python,
the paths this push changed (`--fast-since`, the pull request's head before it, to `--pr-head`) when it can tell,
in up to FAST_SHARDS jobs; nothing else (no images, install, setup page, harness, Go, suites of suslik/, compose or
landing page). The full tier (everything above) runs before a merge: on ready_for_review and the label full-ci.

The publish guards (`make guard`: gitleaks on the exported tree, pins, licences), gitleaks on the new commits and `make lint` are not decided here: they run on
every pull request.

Anything that is not a pull request (a push to main, the schedule, a manual run) or a pull
request whose base cannot be read runs everything but the images, which images.yml builds and
scans on main, nightly and on tags. One exception, so that a push never holds a browsers slot while
pull requests wait (scripts/ci-slot.sh): a push runs the setup page (setup.yml, its browsers suite) only when the
push itself (`--push-base`, the commit before the push) changed what the page is built from or tested with, and
then pictures the smoke screens and those its diff draws, never every screen. Its pull request already ran it; the
nightly run (test.yml's schedule) runs it whole and pictures every screen.

A manual run given a base (`--base`, the `base` input of test.yml) is planned like a pull request: dependabot-licences.yml starts one for the commit it
adds to a Dependabot branch, which its own push cannot trigger.

For a pull request, the changed files are `git diff --name-only --no-renames BASE...HEAD` (the whole
pull request, not the last push; a moved file counts at its old path and its new one). A file counts as:

    site      site/ (the landing page)
    docs      *.md, or anything under docs/
    gateway   suslik/ outside suslik/meetings/
    meetings  suslik/meetings/
    go        telegram-backup/tools/
    code      everything else

A pull request that changes only docs and site/ runs no unit shards: site/ is read by no Python test
(tests/test_ci_changes.py keeps it so), and the docs only by the tests DOCS_TESTS finds, which run in one
job. Every push to main and the nightly run run all of them.

The federation job runs for federation/, the wire vectors it is held to (frontdesk/vectors/), the frontdesk code and
test owner its end-to-end driver signs with, the desk-egress proxy that driver sends both sides through
(stack/cxegress/proxy.py), its own scripts (tests/federation_kat.sh, tests/federation-e2e/) and its workflow.

The setup job runs for any file under setup/ (its *.md too: the gate's README is read by its proof check), and
for nothing else: a change to CI alone does not run the page's browsers (setup.yml is itself a setup file),
under tests/setup-e2e/ (its page job drives
the page with that harness), and for the server's files the page
is built with or held to (suslik/assets/look.css and mascot.webp, suslik/src/pair-page.js).
The harness job runs for tests/setup-e2e/ and what the harness reads: the page's sources (setup/), the release
assets script and the server's package.json; and for the asker page's tests (tests/asker-page/), which use its
Playwright: the page (stack/public/asker/) and the front desk (frontdesk/).
A pull request's unit tests run on the newest Python only, unless it changes the locked requirements
(PYTHON_FILES: what resolves differently per interpreter); every push to main runs both. (Both ran on
every pull request that changed code: twice the unit jobs, for a difference main still catches.) Stdlib only.
"""
from __future__ import annotations

import argparse
import fnmatch
import glob
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHONS = ["3.11", "3.12"]
SHARDS = 8
SHARD_SPECS = [f"{i}/{SHARDS}" for i in range(1, SHARDS + 1)]   # PYTEST_SHARD values

# What a pull request runs on every Python for: the locked requirements, which resolve per interpreter.
PYTHON_FILES = {"requirements-dev.txt", "requirements-dev.in", "stack/scheduler/requirements.txt"}
# CI's own plumbing: a change runs every cheap job, so the change is tested by the jobs it moves.
CI_FILES = {".github/workflows/test.yml", ".github/workflows/suslik.yml", "scripts/ci-changes.py",
            "scripts/dev", "Makefile", "scripts/ci-tmpfs.sh", "scripts/ci-venv.sh",
            ".github/workflows/setup.yml"}
SETUP_PREFIXES = ("setup/", ".github/workflows/setup.yml", "scripts/ci-browsers.sh", "scripts/ci-zbar.sh", "tests/setup-e2e/",
                  "scripts/ci-containers.sh",
                  # the look and the mascot the page is built with, and the server's page held to the same look
                  "suslik/assets/look.css", "suslik/assets/mascot.webp", "suslik/src/pair-page.js")
# What the from-scratch install exercises directly; the rest of the tree is covered by the install
# test on every push to main and nightly.
INSTALL_PREFIXES = ("install", "scripts/install", "scripts/stack", "scripts/e2e-", "scripts/publish-export.sh",
                    "scripts/sync-secrets.sh", "scripts/logins", "scripts/healthcheck.py", "scripts/pins.py",
                    "config/", "stack/", "tests/e2e/", "selfadmin/vaults/", "secrets.template.env",
                    "suslik/meetings/server/Dockerfile", "suslik/meetings/server/requirements",
                    ".github/workflows/install.yml", "scripts/ci-containers.sh", "scripts/ci-buildkit.sh", "scripts/dev",
                    "Makefile")
COMPOSE_PREFIXES = ("stack/", "config/", "secrets.template.env", "connectors/engine/", "scripts/connectors_run.py",
                    "tests/test_cx_sandbox_live.py", "tests/fixtures/connectors/hostile/")
GO_PREFIXES = ("telegram-backup/tools/",)
# What federation.yml builds, holds to and drives (federation/Cargo.toml includes the vectors; the e2e signs with the
# frontdesk code and its test owner, starts the front desk's own image as desk-core, and goes out through the stack's
# desk-egress).
FEDERATION_PREFIXES = ("federation/", "frontdesk/vectors/", ".github/workflows/federation.yml", "tests/federation_kat.sh",
                       "tests/federation-e2e/", "frontdesk/proto.py", "frontdesk/chains.py", "tests/frontdesk_kit.py",
                       "frontdesk/Dockerfile", "frontdesk/core.py", "frontdesk/core_db.py", "frontdesk/core_decide.py",
                       "frontdesk/core_routes.py", "frontdesk/peers.py", "stack/cxegress/proxy.py")
# What tests/setup-e2e reads besides itself (its unit tests run in test.yml's harness job).
# The asker page's tests (tests/asker-page) use the harness's Playwright and run in the same job: the page, the gate
# it talks to (frontdesk/) and the tests themselves.
HARNESS_PREFIXES = ("tests/setup-e2e/", "setup/", "scripts/ci-offline-browser.sh", "scripts/release-assets.sh", "suslik/package.json",
                    "tests/asker-page/", "stack/public/asker/", "frontdesk/")
# The setup page's screens (setup/e2e/visual.spec.mjs STATES) a pull request pictures, by the file that changed:
# a page module pictures the screens it draws, a file with no pixels of its own pictures only the smoke screens, and
# anything else (the look, the layout, the shared UI, the build, the suite itself, a file not listed) every screen.
# The full suite (every screen at every width, the banding and edge checks) runs nightly (push_visual).
VISUAL_SMOKE = ("hero", "done")
VISUAL_SCREENS = {
    "setup/src/hero.js": ("hero",), "setup/src/resume.js": ("hero",), "setup/src/prerelease.js": ("hero",),
    "setup/src/ai.js": ("ai", "step-key", "step-you", "importkey", "importsub", "signin"),
    "setup/src/ai-step.js": ("ai", "step-key", "step-you", "importkey", "importsub", "signin"),
    "setup/src/keys.js": ("services-open", "done-off"),
    "setup/src/services-step.js": ("services", "services-open", "services-late", "services-guide", "done-google"),
    "setup/src/services.js": ("services", "services-open", "services-guide", "done-google", "done-services"),
    "setup/src/catalog.js": ("cloud", "backups-hetzner"),
    "setup/src/signin.js": ("cloud-signin", "linux-signin"), "setup/src/signin-step.js": ("cloud-signin", "linux-signin"),
    "setup/src/vault.js": ("step-key",), "setup/src/relay.js": ("linux", "linux-nat"),
    "setup/src/cloud.js": ("step-server", "cloud", "token", "other", "progress", "backups-hetzner"),
    "setup/src/progress.js": ("progress", "progress-no-backups", "silent", "signin", "services-late"),
    "setup/src/done.js": ("done", "done-off", "done-backup", "done-unchecked", "done-key", "done-google", "done-services"), "setup/src/qr.js": ("done", "done-off"),
    "setup/src/backups.js": ("backups-hetzner", "backups-other", "done-backup"),
    "setup/src/backups-step.js": ("backups-hetzner", "backups-other", "linux-backups"), "setup/src/backup-auto.js": ("backups-hetzner", "done-backup"),
    "setup/src/linux.js": ("linux", "linux-nat", "signin"), "setup/src/mac.js": ("mac",),
    "setup/src/steps.js": ("step-key", "step-you", "step-server", "linux"),
    "setup/src/answers.js": ("step-you", "step-server", "linux"),
}
# No pixels of their own: the gate, the page's unit tests, the wire and network code, the harness and the landing page.
VISUAL_NONE = ("setup/gate/", "setup/test/", "setup/check-network.mjs", "setup/src/wire.js", "setup/src/api.js",
               "setup/src/base32.js", "setup/src/gate-host.js", "tests/setup-e2e/", "scripts/ci-zbar.sh",
               "scripts/ci-containers.sh", "suslik/src/pair-page.js")


def visual(changed: list[str] | None) -> str:
    """The screens to picture: "all", or a space-separated list (the smoke screens and those the changes draw)."""
    if changed is None:
        return "all"
    screens = set(VISUAL_SMOKE)
    for p in changed:
        if not p.startswith(SETUP_PREFIXES) or p.startswith(VISUAL_NONE) or (p.endswith(".md") and not p.startswith("setup/src/")):
            continue
        if p in VISUAL_SCREENS:
            screens.update(VISUAL_SCREENS[p])
        else:
            return "all"
    return " ".join(sorted(screens))


SITE_PREFIX = "site/"
# The areas a pull request may change and still run no unit shards (only the tests that read its docs).
LIGHT_AREAS = {"docs", "site"}
# A test reads a doc when its code (comments aside), or a helper module of tests/ or a script it names, names the
# doc's file, or when the test itself walks the whole tree or globs Markdown. Over-inclusive on purpose: a doc only a test
# outside this set reads is still checked every night. 80: experimental's tree has 61 for its README and two guides.
DOCS_TESTS_MAX = 80
TREE_WIDE = re.compile(r"ls-files|os\.walk\(|\*\.md\b")


def _code(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return "\n".join(line for line in f if not line.lstrip().startswith("#"))
    except OSError:
        return ""


def docs_tests(changed: list[str], root: str = None) -> list[str]:
    """The test files (tests/test_*.py, sorted) that may read one of the changed docs."""
    root = root or ROOT
    names = {os.path.basename(p) for p in changed}

    def names_one(code: str) -> bool:
        return any(n in code for n in names)

    tests = sorted(glob.glob(os.path.join(root, "tests", "test_*.py")))
    # the helpers and scripts that name a changed doc (their tree walks are over data, not over the repository)
    helpers = [p for p in glob.glob(os.path.join(root, "tests", "*.py")) if p not in tests]
    helpers += glob.glob(os.path.join(root, "scripts", "*.py")) + glob.glob(os.path.join(root, "scripts", "*.sh"))
    readers = {os.path.splitext(os.path.basename(p))[0] for p in helpers if names_one(_code(p))}
    readers.discard("conftest")       # every test loads it: it reads no doc (tests/test_ci_changes.py)
    out = []
    for path in tests:
        code = _code(path)
        if TREE_WIDE.search(code) or names_one(code) or any(re.search(r"\b" + re.escape(r) + r"\b", code) for r in readers):
            out.append(os.path.relpath(path, root).replace(os.sep, "/"))
    return out


# A change to any of these rebuilds and rescans every image.
IMAGE_FILES = {".github/workflows/images.yml", "scripts/ci-scan-gate.py", "scripts/ci-image-scan.sh",
               "scripts/pins.py"}
# Files outside an image's context that its image job also tests (test.yml, job image, tests/test_public_edge_live.py):
# the edge's configurations and the live rate-limit test, on the image it has just built; and the asker host's block
# for an experimental machine's own Caddy, which that job runs `caddy validate` on: scripts/experimental.py renders it
# and docs/modules/circles.md shows it. The test also renders the edge's Caddyfile with scripts/stack-init.py and takes
# the stock Caddy from stack/compose.yml; the experimental overlay is what runs the edge as desk-edge.
IMAGE_ALSO = {"public-edge": ("stack/public/Caddyfile.tmpl", "stack/public/asker-edge.Caddyfile",
                              "tests/test_public_edge_live.py", "scripts/experimental.py", "docs/modules/circles.md",
                              "scripts/stack-init.py", "stack/compose.yml",
                              "stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml")}
# What the front desk's live isolation test (test.yml's isolation job) builds its project from: compose's networks and
# the front desk's services, the overlay's desk-edge, the edge's image and configuration, the front desk's base image
# and code, the directories stack-init makes for them, and the test itself.
ISOLATION_PREFIXES = ("frontdesk/", "stack/compose.yml", "stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml",
                      "scripts/stack-init.py", "stack/public-edge/", "stack/public/asker-edge.Caddyfile",
                      "tests/test_circles_isolation_live.py", "tests/frontdesk_core_kit.py", "scripts/ci-slot.sh")


def area(path: str) -> str:
    if path.startswith("suslik/meetings/"):
        return "meetings"
    if path.startswith(SITE_PREFIX):
        return "site"
    if path.endswith(".md") or path.startswith("docs/"):
        return "docs"
    if path.startswith("suslik/"):
        return "gateway"
    if path.startswith(GO_PREFIXES):
        return "go"
    return "code"


# Tests the gateway's image leaves out (suslik/.dockerignore, its Dockerfile's COPY lines): they change no image.
# tests/test_ci_changes.py fails when that stops being true.
GATEWAY_CONTEXT, GATEWAY_TESTS = "suslik", "suslik/test/"


def _under(path: str, context: str) -> bool:
    context = os.path.normpath(context)
    if context == GATEWAY_CONTEXT and path.startswith(GATEWAY_TESTS):
        return False
    return path.startswith(context.rstrip("/") + "/")


def push_visual(changed: list[str] | None) -> str:
    """A push to main pictures the smoke screens and those its diff draws, never every screen (the nightly run does)."""
    v = visual(changed) if changed is not None else "all"
    return " ".join(sorted(VISUAL_SMOKE)) if v == "all" else v


def tested(p: dict) -> dict:
    """A push of a tree whose pull request's gate passed (the merge commit it tested is this push's tree, byte for byte):
    nothing runs again, not a suite, a shard or an image. The nightly run takes the rest, as after any gate."""
    return {**{k: False for k, v in p.items() if isinstance(v, bool)}, "pythons": p["pythons"], "shards": [],
            "pytests": "", "images": [], "visual": p["visual"], "deferred": ""}


def for_push(p: dict, pushed: list[str] | None) -> dict:
    """A push's plan from the everything-plan: the screens its own diff draws, and the page (setup.yml) only when that
    diff touched it (its pull request ran it already). `pushed` is None when the push's base cannot be read: all."""
    p = {**p, "visual": push_visual(pushed)}
    if pushed is not None:
        p["setup"] = any(x.startswith(SETUP_PREFIXES) for x in pushed)
    return p


# The fast tier's unit tests (the PR gate, owner 18 Dec 2026: a verdict in about 3 minutes). A change to Python code
# runs EVERY test file but the mutant files (tests/test_*mutant*.py): about 15 process-minutes, dealt by weight to
# GATE_SHARDS jobs of GATE_PROCS processes on the quick runners (shards "g1/3".."g3/3", tests/conftest.py), so no test is left out by a guess
# about what a change can reach. The mutant files of the changed sources (MUTANT_TARGETS) that fit
# FAST_MUTANT_SECONDS run beside them in shards of their own ("m1/n"); the longer ones wait for the nightly run.
# A docs or landing-page change alone takes only the tests that read it (fast_tests: the test files the change
# touches, those naming a changed file, those walking the tree). A change to what every test loads (conftest, the
# locked requirements) runs the whole suite in the usual shards.
FAST_ALL = {"tests/conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg"} | PYTHON_FILES
FAST_FILES_PER_SHARD = 12      # the 24 files every run takes (the tree-wide tests) ran 3.4 min in one job
FAST_SHARDS = 4
# The gate's non-mutant tests: GATE_SHARDS jobs of GATE_PROCS pytest processes each (scripts/ci-unit-parallel.py). A
# shard waits more than it computes (58 s of CPU in 139 s, 18 Dec), so 12 processes answer in about 90 s while one gate
# holds 4 quick runners for its tests. 18 Dec, experimental's suite: 2 jobs took 3.6 and 4.5 min, 3 jobs 2.9; so 4
# jobs of 8 processes (most of them waiting) on 26 quick runners
GATE_SHARDS = 4
GATE_PROCS = 8
GATE_SPECS = [f"g{i}/{GATE_SHARDS}" for i in range(1, GATE_SHARDS + 1)]
# the jobs the gate keeps when the change needs them, on the quick runners beside its unit shards: each about 2 minutes
# on the box (18 Dec: compose 10 s, go 2.1, gateway 1.7, meetings 2.2 at the median, site 1.8, the setup-e2e harness
# 2.5). Every other job a change turns on (the setup page and its browsers, the install, the images, and those of
# FAST_KEEP's future) is left to the nightly run and named in the verdict ("deferred", for_fast): none goes unnamed
FAST_KEEP = {"compose", "go", "gateway", "meetings", "site", "harness"}

# The mutant harnesses copy the sources they break into a scratch tree instead of importing them, so no import and no
# path in their code names what they test: each one's sources, by path prefix (tests/test_ci_changes.py fails when a
# mutant file is not here, or names a source no prefix of its entry covers). A change under a prefix takes the file:
# the full tier runs every shard for any such change anyway; the fast tier takes those that fit FAST_MUTANT_SECONDS
# each (tests/shard-weights.json) and leaves the rest to the full tier, saying so in the run's summary.
MUTANT_TARGETS = {
    "tests/test_extension_mutants.py": ("scripts/", "connectors/", "config/", "suslik/src/", "suslik/connectors/",
                                        "graph-tools/graphs_api.py", "stack/", "tests/fixtures/extensions/golden",
                                        "tests/fixtures/instance.env", "tests/extension_guards.py"),
    # the owner's exception to the shrink-only tables: what test_extension_mutants.py reads, and that file itself
    "tests/test_extension_shrink_mutants.py": ("scripts/", "connectors/", "config/", "suslik/src/", "suslik/connectors/",
                                               "graph-tools/graphs_api.py", "stack/", "tests/fixtures/extensions/golden",
                                               "tests/fixtures/instance.env", "tests/extension_guards.py",
                                               "tests/test_extension_mutants.py"),
    "tests/test_frontdesk_mutants.py": ("frontdesk/", "tests/frontdesk_mutants.py", "graph-tools/contours.py"),
    "tests/test_frontdesk_release_mutants_*.py": ("frontdesk/", "tests/frontdesk_mutants.py", "graph-tools/contours.py"),
    # the drafter's mutants: the copy of frontdesk/, the kits copy_tree puts beside it, and the one test file they run
    "tests/test_frontdesk_drafter_mutants.py": ("frontdesk/", "tests/frontdesk_mutants.py", "tests/frontdesk_core_kit.py",
                                                "tests/frontdesk_kit.py", "tests/test_frontdesk_drafter.py",
                                                "graph-tools/contours.py"),
    # answering any question that fits the circle: the copy of frontdesk/, the kits and the drafter's tests it imports
    "tests/test_circles_parts_drafting_mutants.py": ("frontdesk/", "tests/frontdesk_mutants.py",
                                                     "tests/frontdesk_core_kit.py", "tests/frontdesk_kit.py",
                                                     "tests/test_frontdesk_drafter.py",
                                                     "tests/test_circles_parts_drafting.py", "graph-tools/contours.py"),
    # "send Suslik's answer if I don't": the copy of frontdesk/, the kits and tests copy_tree puts beside it, and the
    # two test files its mutants run
    "tests/test_circles_auto_draft_mutants.py": (
        "frontdesk/", "tests/frontdesk_mutants.py", "tests/frontdesk_core_kit.py", "tests/frontdesk_kit.py",
        "tests/test_frontdesk_core.py", "tests/test_frontdesk_core_review.py", "tests/test_circles_auto_draft.py",
        "tests/test_frontdesk_render.py", "tests/gate_kit.py", "tests/test_frontdesk_gate_auto.py",
        "graph-tools/contours.py"),
    # circles' scheduled jobs and an experimental instance's inputs: what they break, and the tests each one runs
    "tests/test_circles_jobs_mutants.py": (
        "scripts/circles-jobs.sh", "scripts/experimental.py", "scripts/desk-inputs.py", "scripts/trip-detect.sh",
        "scripts/calendar-export.py", "config/instance_settings.sh", "config/instance_settings.py", "frontdesk/",
        "tests/test_circles_jobs.py", "tests/test_desk_inputs.py", "tests/test_frontdesk_daysign.py",
        "tests/test_calendar_horizon.py", "tests/test_experimental.py",
        "tests/test_frontdesk_genesis.py", "tests/frontdesk_kit.py"),
    "tests/test_circles_first_start_mutants.py": (
        "stack/compose.yml", "stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml",
        "frontdesk/", "stack/public/asker/", "tests/frontdesk_mutants.py", "tests/frontdesk_core_kit.py",
        "graph-tools/contours.py", "tests/frontdesk_kit.py", "tests/gate_kit.py", "tests/test_circles_e2e.py", "tests/circles_undo_kit.py",
        "tests/circles_every_question_kit.py", "tests/test_circles_late_flag.py", "tests/circles_open_list_kit.py",
        "tests/test_circles_standing.py", "tests/test_circles_reading.py", "tests/test_circles_own_keys.py",
        "tests/test_circles_release_hold.py", "tests/test_circles_asked_day.py", "tests/test_circles_set3_send.py",
        "tests/test_frontdesk_core.py", "tests/test_frontdesk_llm.py"),
    "tests/test_contours_mutants.py": ("graph-tools/contours.py", "graph-tools/contour_label.py",
                                       "graph-tools/trip_detect.py", "tests/test_trip_detect.py",
                                       "graph-tools/circles_api.py", "tests/test_circles_api.py",
                                       "graph-tools/contour_parts.py", "tests/test_contour_parts.py",
                                       "graph-tools/fact_importance.py", "graph-tools/fact_sorting.py"),
    "tests/test_desk_egress_mutants.py": ("stack/cxegress/",),
    "tests/test_frontdesk_gate_mutants*.py": ("frontdesk/", "tests/gate_kit.py", "tests/frontdesk_kit.py",
                                              "stack/public/asker-edge.Caddyfile", "connectors/",
                                              "config/instance_settings.py"),
    "tests/test_keyring_mutants.py": ("keyring/", "graph-tools/contour_seal.py", "graph-tools/profiles.py"),
    # desk-core's mutants and their parts: the copy of frontdesk/ and what copy_tree puts beside it, and the tests
    # each mutant runs there, taken from tests/
    "tests/test_frontdesk_core_mutants*.py": (
        "frontdesk/", "scripts/qr_text.py", "connectors/platform/circles/connector.json", "graph-tools/contours.py",
        "openclaw/skills/people-registry/", "tests/frontdesk_core_kit.py", "tests/frontdesk_kit.py",
        "tests/test_frontdesk_core.py", "tests/test_frontdesk_core_peers.py", "tests/test_frontdesk_core_review.py",
        "tests/test_frontdesk_entrypoints.py", "tests/test_frontdesk_approver_rules.py",
        "tests/test_frontdesk_genesis.py", "tests/test_frontdesk_llm.py", "tests/test_frontdesk_peers.py"),
    # the read-only copy's pass, gate and refresh: the files its mutants break, and the tests each mutant runs
    "tests/test_sealed_copy_mutant*.py": (
        "graph-tools/sealed_copy.py", "graph-tools/server.py", "graph-tools/profiles.py", "graph-tools/engine.py",
        "graph-tools/graphs_api.py", "scripts/experimental.py", "tests/conftest.py",
        "tests/test_sealed_copy_mutants.py", "tests/test_sealed_copy_routes.py", "tests/test_sealed_copy.py",
        "tests/test_experimental.py", "tests/test_graphtools_graphs_api.py", "tests/test_graphtools_network.py"),
    # the raw-text units of locked contours: the files its mutants break, and the tests each mutant runs
    "tests/test_sealed_units_mutants.py": (
        "graph-tools/server.py", "graph-tools/contour_label.py", "graph-tools/contour_seal.py",
        "graph-tools/contours.py", "graph-tools/rawindex.py", "graph-tools/vault_search.py", "graph-tools/ask.py",
        "graph-tools/circles_api.py", "graph-tools/memory_evidence.py", "graph-tools/graphs_api.py",
        "graph-tools/lexicon.py",
        "tests/conftest.py", "tests/test_sealed_copy_mutants.py", "tests/test_sealed_units.py",
        "tests/test_sealed_units_routes.py", "tests/test_sealed_copy_routes.py", "tests/test_contour_seal.py",
        "tests/test_contour_label.py", "tests/test_graphtools_ask.py"),
    # not a harness: every mutant's text, read in place where each harness copies it from
    "tests/test_mutant_anchors.py": ("frontdesk/", "graph-tools/", "keyring/", "stack/cxegress/", "scripts/circles-jobs.sh",
                                     "scripts/desk-inputs.py", "scripts/experimental.py", "tests/extension_guards.py"),
}
MUTANT_FILES = "tests/test_*mutant*.py"
FAST_MUTANT_SECONDS = 180      # a mutant file longer than this (CI's weight) waits for the full tier
MUTANT_SHARD_SECONDS = 120     # the mutant files a gate takes, dealt by weight to shards of about this many seconds,
MUTANT_SHARDS = 6              # at most this many (18 Dec: 3 shards of 180 s held experimental's gate at 3 min)
SCOPE_MAX_FILES = 300          # a gate's change of more files runs every mutant of its mutant files
UNKNOWN_MUTANT_SECONDS = 60


def mutant_tests(changed: list[str], root: str = None) -> list[str]:
    """The mutant test files whose sources (MUTANT_TARGETS) a change touches, sorted."""
    root = root or ROOT
    out = set()
    for path in glob.glob(os.path.join(root, MUTANT_FILES)):
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        prefixes = [t for k, v in MUTANT_TARGETS.items() if fnmatch.fnmatchcase(rel, k) for t in v]
        if any(p == t or p.startswith(t if t.endswith("/") else t + "/") for p in changed for t in prefixes):
            out.add(rel)
    return sorted(out)


def _weights(root: str) -> dict:
    """The seconds the unit job deals by (tests/conftest.py weights()): the run's measured snapshot (SHARD_WEIGHTS)
    over tests/shard-weights.json."""
    try:
        with open(os.path.join(root, "tests", "shard-weights.json"), encoding="utf-8") as f:
            out = json.load(f)
    except (OSError, ValueError):
        out = {}
    if os.environ.get("SHARD_WEIGHTS"):
        with open(os.environ["SHARD_WEIGHTS"], encoding="utf-8") as f:
            out.update(json.load(f))
    return out


def fast_mutants(changed: list[str], root: str = None) -> tuple[list[str], list[str]]:
    """(taken, left to the full tier): the changed sources' mutant files, those of FAST_MUTANT_SECONDS or less taken."""
    root = root or ROOT
    weights = _weights(root)
    taken, left, spent = [], [], 0.0
    for t in sorted(mutant_tests(changed, root), key=lambda t: (weights.get(t, UNKNOWN_MUTANT_SECONDS), t)):
        w = weights.get(t, UNKNOWN_MUTANT_SECONDS)
        # one file within a job's minutes, and all of them within the fast tier's jobs (the other tests share them)
        if w <= FAST_MUTANT_SECONDS and spent + w <= (FAST_SHARDS - 1) * FAST_MUTANT_SECONDS:
            taken.append(t)
            spent += w
        else:
            left.append(t)
    return sorted(taken), sorted(left)


def fast_tests(changed: list[str], root: str = None) -> list[str] | None:
    """The test files a fast-tier run takes, sorted; None when it takes them all."""
    root = root or ROOT
    if any(p in FAST_ALL for p in changed):
        return None
    out = {p for p in changed if re.fullmatch(r"tests/test_[^/]+\.py", p) and os.path.exists(os.path.join(root, p))}
    out |= set(docs_tests(changed, root))
    out |= set(fast_mutants(changed, root)[0])
    stems = {os.path.splitext(os.path.basename(p))[0] for p in changed if p.endswith(".py")} - {"__init__", "conftest"}
    if stems:
        imports = re.compile(r"^\s*(?:from|import)\s+[\w.]*\b(?:" + "|".join(map(re.escape, sorted(stems))) + r")\b", re.M)
        for path in glob.glob(os.path.join(root, "tests", "test_*.py")):
            if imports.search(_code(path)):
                out.add(os.path.relpath(path, root).replace(os.sep, "/"))
    return sorted(out)


def for_fast(p: dict, changed: list[str] | None, root: str = None) -> dict:
    """A fast-tier run's plan (the PR gate) from the full one: every non-mutant test, the changed code's short mutant
    files, nothing long."""
    # every job the plan turns on or off (the suites of suslik/, Go, the setup page, its harness, the landing page, the
    # install): off but the cheap ones (FAST_KEEP); and no images
    out = {**p, **{k: False for k, v in p.items() if isinstance(v, bool) and k not in FAST_KEEP}, "images": [],
           "pythons": PYTHONS[-1:]}
    # what the change needs that the gate does not run: named in its verdict
    jobs = [f"job:{k}" for k, v in sorted(p.items()) if v is True and k not in FAST_KEEP]
    jobs += [f"image:{i['name']}" for i in p.get("images", [])]
    out["deferred"] = " ".join(jobs)
    out["scope"] = ""
    if not p["shards"]:
        return out                                          # no Python test reads what changed
    tests = None if changed is None else fast_tests(changed, root)
    if tests is None:
        return {**out, "shards": SHARD_SPECS, "pytests": ""}   # what every test loads changed: all of it, as usual
    if p["pytests"]:                                        # docs or the landing page alone: the tests that read them
        tests = sorted(set(tests) | set(p["pytests"].split()))
        if len(tests) > FAST_SHARDS * FAST_FILES_PER_SHARD:
            return {**out, "shards": SHARD_SPECS, "pytests": ""}
        if not tests:
            return {**out, "shards": [], "pytests": ""}
        seconds = sum(_weights(root or ROOT).get(t, 1.0) for t in tests)
        n = min(FAST_SHARDS, max(-(-len(tests) // FAST_FILES_PER_SHARD), -(-int(seconds) // FAST_MUTANT_SECONDS)))
        return {**out, "shards": [f"{i}/{n}" for i in range(1, n + 1)], "pytests": " ".join(tests)}
    # code: every non-mutant test in the gate's shards, and in their own the changed sources' short mutant files and
    # every mutant file the change edits itself, however long: no other shard of the gate runs a mutant file
    own = [x for x in changed if fnmatch.fnmatchcase(x, MUTANT_FILES) and os.path.exists(os.path.join(root or ROOT, x))]
    taken, left = fast_mutants(changed, root)
    mutants = sorted(set(taken) | set(own))
    out["deferred"] = " ".join(jobs + sorted(set(left) - set(mutants)))
    seconds = sum(_weights(root or ROOT).get(t, UNKNOWN_MUTANT_SECONDS) for t in mutants)
    m = min(MUTANT_SHARDS, max(len(mutants) and 1, -(-int(seconds) // MUTANT_SHARD_SECONDS)))
    # the changed files, for the mutant files that run only the mutants a change can reach (tests/mutant_scope.py);
    # too many, and every mutant runs
    out["scope"] = " ".join(sorted(changed)) if len(changed) <= SCOPE_MAX_FILES else ""
    return {**out, "shards": GATE_SPECS + [f"m{i}/{m}" for i in range(1, m + 1)], "pytests": " ".join(mutants)}


def plan(changed: list[str] | None, head_images: list[dict], base_images: list[dict] | None = None) -> dict:
    """What to run. `changed` is None when everything runs (not a pull request, or no base)."""
    if changed is None:
        return {"pythons": PYTHONS, "shards": SHARD_SPECS, "pytests": "", "gateway": True, "meetings": True,
                "compose": True, "go": True, "setup": True, "harness": True, "site": True, "install": True,
                "isolation": True, "federation": True, "images": [], "visual": "all", "deferred": ""}
    areas = {area(p) for p in changed}
    ci = any(p in CI_FILES for p in changed)
    built = [p for p in changed if area(p) != "docs"]       # a README in a build context changes no image
    prior = {i["name"]: i for i in (base_images or [])}
    every_image = any(p in IMAGE_FILES for p in changed)
    images = [i for i in head_images
              if every_image or prior.get(i["name"]) != i or any(_under(p, i["context"]) for p in built)
              or any(p in IMAGE_ALSO.get(i["name"], ()) for p in changed)]
    light = bool(areas) and areas <= LIGHT_AREAS and not ci
    pytests = docs_tests([p for p in changed if area(p) == "docs"]) if light and "docs" in areas else []
    if light:      # a fixture of a mutant file can be a doc
        pytests = sorted(set(pytests) | set(mutant_tests(changed)))
    if len(pytests) > DOCS_TESTS_MAX:       # most of the suite: its shards are quicker than one job
        light, pytests = False, []
    return {
        "pythons": PYTHONS if any(p in PYTHON_FILES for p in changed) else PYTHONS[-1:],
        "shards": (["1/1"] if pytests else []) if light else SHARD_SPECS,
        "pytests": " ".join(pytests),
        "gateway": ci or "gateway" in areas,
        "meetings": ci or "meetings" in areas,
        "compose": ci or any(p.startswith(COMPOSE_PREFIXES) for p in built),
        "go": ci or "go" in areas,
        # the browsers suite is the run's longest job: only for what the page is built from or tested with
        "setup": any(p.startswith(SETUP_PREFIXES) for p in changed),
        "harness": ci or any(p.startswith(HARNESS_PREFIXES) for p in changed),
        "site": ci or "site" in areas,
        "install": bool(images) or any(p.startswith(INSTALL_PREFIXES) for p in built),
        "isolation": ci or any(p.startswith(ISOLATION_PREFIXES) for p in built),
        "federation": any(p.startswith(FEDERATION_PREFIXES) for p in changed),
        "images": images,
        "visual": visual(changed),
        "deferred": "",         # the gate's mutant files left to the nightly run (for_fast), named in its verdict
    }


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", ROOT, *args], capture_output=True, text=True, check=True).stdout


def changed_files(base: str, head: str) -> list[str]:
    return [p for p in _git("diff", "--name-only", "--no-renames", f"{base}...{head}").splitlines() if p]


def current_base(base: str, head: str) -> str:
    """The base a pull request's run is planned against: its merge's first parent when HEAD is that merge.

    The run checks out GitHub's merge of the pull request into its base branch as the branch is now
    (refs/pull/N/merge), but the event's base.sha can be older, and a diff from it counts every commit the base
    branch got since as this change's own (14 Dec 2026: a README change on a branch 24 commits behind main built
    and scanned all 13 images, 2,556 runner-minutes that day). Any other base, or a HEAD that is not a merge
    over it, is kept."""
    parents = _git("rev-list", "--parents", "-n", "1", head).split()[1:]
    if len(parents) == 2 and subprocess.run(["git", "-C", ROOT, "merge-base", "--is-ancestor", base, parents[0]],
                                            capture_output=True).returncode == 0:
        return parents[0]
    return base


def _pins():
    spec = importlib.util.spec_from_file_location("pins_for_changes", os.path.join(ROOT, "scripts", "pins.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base_images(pins, base: str) -> list[dict]:
    """The build matrix of the base commit, read from a temporary worktree of it."""
    with tempfile.TemporaryDirectory() as tmp:
        tree = os.path.join(tmp, "base")
        _git("worktree", "add", "--detach", "--quiet", tree, base)
        try:
            return pins.build_matrix(tree)
        finally:
            _git("worktree", "remove", "--force", tree)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--event", required=True)
    ap.add_argument("--base", default="")
    ap.add_argument("--push-base", default="", help="a push's commit before it: the screens its diff draws")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--tier", default="full", choices=("fast", "full"), help="fast: a push to a pull request (fast_tests)")
    ap.add_argument("--fast-since", default="", help="unused (the gate plans from the whole diff); still accepted")
    ap.add_argument("--pr-head", default="", help="fast tier: the pull request's head")
    ap.add_argument("--summary")
    ap.add_argument("--tested", action="store_true",
                    help="a push whose tree a pull request's gate passed already (test.yml): nothing to run again")
    a = ap.parse_args(argv)
    pins = _pins()
    head_images = pins.build_matrix(ROOT)
    changed = base_images = None
    if a.base:
        try:
            if a.event == "pull_request":
                a.base = current_base(a.base, a.head)
            changed = changed_files(a.base, a.head)
            base_images = _base_images(pins, a.base)
        except subprocess.CalledProcessError as e:
            print(f"ci-changes: cannot read the base {a.base} ({e.stderr.strip()}); running everything", file=sys.stderr)
            changed = None
    p = plan(changed, head_images, base_images)
    pushed = None
    if a.event == "push" and changed is None:
        if a.push_base and not set(a.push_base) <= {"0"}:
            try:
                pushed = changed_files(a.push_base, a.head)
            except subprocess.CalledProcessError as e:
                print(f"ci-changes: cannot read the push's base {a.push_base} ({e.stderr.strip()})", file=sys.stderr)
        p = for_push(p, pushed)
    if a.tier == "fast":
        # the gate decides the merge: the whole pull request's diff against its base, never only this push's (a push
        # touching only docs after one that changed code would leave that code's mutants out). --fast-since is read
        # no more; kept so that a run of an older workflow file still parses. A push to main or experimental: what it
        # changed since the branch's last passing push run (scripts/ci-push-base.sh); unreadable, the whole suite
        p = for_fast(p, pushed if a.event == "push" else changed)
    if a.tested:
        p = tested(p)
    for key, value in p.items():
        print(f"{key}={json.dumps(value) if isinstance(value, list) else value if key in ('visual', 'pytests', 'deferred', 'scope') else str(value).lower()}")
    if a.summary:
        with open(a.summary, "a", encoding="utf-8") as f:
            f.write("### What this run checks\n\n")
            if a.tier == "fast":
                f.write("The gate (fast tier): lint, the guards, gitleaks, every unit test but the mutant files (python "
                        f"{PYTHONS[-1]}), and the short mutant files of the changed sources. Everything else runs nightly "
                        "and in the full tier (the label full-ci).\n\n")
                if p["deferred"]:
                    f.write(f"Left to the nightly run, longer than {FAST_MUTANT_SECONDS} s each (named in the verdict too): "
                            f"{', '.join(p['deferred'].split())}.\n\n")
            f.write("Every change: lint, the publish guards (gitleaks on the exported tree, pins, licences), gitleaks on the new commits.\n\n")
            if changed is None:
                f.write(f"Not a pull request ({a.event}): everything.\n\n")
            else:
                f.write(f"{len(changed)} changed file(s), areas: {', '.join(sorted({area(x) for x in changed})) or 'none'}.\n\n")
            f.write("| job | runs |\n|---|---|\n")
            if not p["shards"]:
                f.write("| unit tests | none: no Python test reads what changed |\n")
            elif any(x.startswith("g") for x in p["shards"]):
                mut = p["pytests"].split()
                f.write(f"| unit tests | python {', '.join(p['pythons'])}, every non-mutant test in {GATE_SHARDS} shards"
                        f"{f'; {len(mut)} mutant file(s): ' + ', '.join(mut) if mut else '; no mutant file'} |\n")
            elif p["pytests"]:
                f.write(f"| unit tests | python {', '.join(p['pythons'])}, the {len(p['pytests'].split())} test files that read the changed docs |\n")
            else:
                f.write(f"| unit tests | python {', '.join(p['pythons'])}, {len(p['shards'])} shards each |\n")
            for key in ("gateway", "meetings", "compose", "go", "setup", "harness", "site", "install", "isolation",
                        "federation"):
                f.write(f"| {key} | {'yes' if p[key] else 'no'} |\n")
            f.write(f"| images | {', '.join(i['name'] for i in p['images']) or 'none'} |\n")
            if p["setup"]:
                f.write(f"| setup page screens pictured | {p['visual']}{'' if p['visual'] == 'all' else ' (every screen nightly)'} |\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
