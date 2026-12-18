# SPDX-License-Identifier: AGPL-3.0-only
"""Every compose stack CI starts on the CI server runs in a runners' slice. Docker's systemd driver puts a container
without a cgroup parent in system.slice, outside the runners' cap; `docker run` has its own guard
(tests/test_ci_containers.py), and this is the same for `docker compose up`."""
import importlib.util
import json
import os
import re
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FED = os.path.join(ROOT, "tests", "federation-e2e")


def _driver(monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec = importlib.util.spec_from_file_location("federation_e2e_run_slice", os.path.join(FED, "run.py"))
    run = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run)
    return run


def _files(argv):
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-f"]


def test_in_ci_every_container_of_the_two_susliks_runs_in_the_runners_slice(monkeypatch, tmp_path):
    run = _driver(monkeypatch)
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.delenv("E2E_IMAGE", raising=False)
    with open(os.path.join(FED, "compose.yml"), encoding="utf-8") as f:
        services = set(yaml.safe_load(f)["services"])
    assert set(run.SERVICES) == services        # the override is written from SERVICES
    stack = run.Stack()
    for args in (("up", "-d", "--wait"), ("up", "-d", "--no-deps", "alex-core")):
        files = _files(stack.compose_argv(*args))
        assert files[0] == os.path.join(FED, "compose.yml") and len(files) == 2, files
        with open(files[1], encoding="utf-8") as f:
            assert json.load(f) == {"services": {s: {"cgroup_parent": "ghr-jobs.slice"} for s in services}}


def test_outside_ci_the_two_susliks_ask_for_no_slice(monkeypatch, tmp_path):
    run = _driver(monkeypatch)
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    files = _files(run.Stack().compose_argv("up", "-d"))
    assert files == [os.path.join(FED, "compose.yml")]


# What in tests/ starts a compose stack, and how it puts each container in a slice. A new one fails here until it is
# capped and listed; one that no workflow and no scripts/dev part runs is listed with None.
STARTERS = {
    "tests/e2e/circles_run.py": "cgroup_parent=SLICE",
    "tests/federation-e2e/run.py": '{"cgroup_parent": CI_SLICE}',
    "tests/test_circles_isolation_live.py": 'cap["cgroup_parent"] = CGROUP_PARENT',
    "tests/e2e/memory_subscription_e2e.sh": None,
}
DOCKER_COMPOSE = re.compile(r'''"docker",\s*"compose"|^\s*(?:\S+\(\)\s*\{\s*)?docker compose\b''', re.M)
UP = re.compile(r'''compose\b.*\bup\b|["']up["'],\s*["']-d["']|\bup\s+-d\b''')


def test_every_compose_stack_ci_starts_is_in_a_runners_slice():
    found = set()
    for top, _dirs, names in os.walk(os.path.join(ROOT, "tests")):
        if os.sep + "fixtures" in top:
            continue
        for name in names:
            path = os.path.join(top, name)
            rel = os.path.relpath(path, ROOT)
            if not name.endswith((".py", ".sh")) or rel == "tests/test_ci_compose_slice.py":
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
            if DOCKER_COMPOSE.search(text) and any(UP.search(line) for line in text.splitlines()
                                                   if not line.lstrip().startswith("#")):
                found.add(rel)
    assert found == set(STARTERS), found ^ set(STARTERS)
    with open(os.path.join(ROOT, ".github", "workflows", "test.yml"), encoding="utf-8") as f:
        wf = f.read()
    with open(os.path.join(ROOT, "scripts", "dev"), encoding="utf-8") as f:
        dev = f.read()
    with open(os.path.join(ROOT, "tests", "e2e", "circles_run.py"), encoding="utf-8") as f:
        assert re.search(r'^SLICE = "ghr-(?:jobs|browsers)\.slice"$', f.read(), re.M)
    assert "CIRCLES_LIVE_CGROUP_PARENT: ghr-browsers.slice" in wf
    for rel, how in STARTERS.items():
        with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
            text = f.read()
        if how is None:
            name = os.path.basename(rel)
            assert name not in dev and not any(name in open(os.path.join(ROOT, ".github", "workflows", w),
                                                            encoding="utf-8").read()
                                               for w in os.listdir(os.path.join(ROOT, ".github", "workflows"))), rel
        else:
            assert how in text, rel
