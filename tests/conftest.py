# SPDX-License-Identifier: AGPL-3.0-only
"""Make the custom skill modules importable from tests.

Test code lives at the project root (NOT under the bind-mounted ``openclaw/``
config dir) so it is never shipped into the runtime gateway container. Each
skill's script lives in its own skill dir under ``openclaw/skills/<name>/``; we
add every such dir to ``sys.path`` so tests can ``import query``/``import
capture`` etc.
"""

import os
import sys

import pytest

# Hermetic settings: tests never read the host's config/instance.env or its rule files. They
# run against the fixture identity and rules below, set before any module under test is imported.
_HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["MYBOT_INSTANCE_ENV"] = os.path.join(_HERE, "fixtures", "instance.env")
os.environ["MYBOT_RULES_DIR"] = os.path.join(_HERE, "fixtures", "rules")
# The web panel answers only its proxy (Caddy); in tests the client is on 127.0.0.1.
os.environ["PANEL_TRUSTED_PROXY"] = "127.0.0.1"
# refresh-secrets-status.py copies the panel's API token to the gateway's key dir: never the real one.
os.environ["SUSLIK_GATEWAY_KEYS"] = os.path.join(_HERE, "fixtures", "no-suslik-gateway-keys")
os.environ.pop("MYBOT_CONFIG_DIR", None)
sys.path.insert(0, os.path.abspath(os.path.join(_HERE, "..", "config")))

_SKILLS_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "openclaw", "skills")
)
if os.path.isdir(_SKILLS_ROOT):
    # not self-admin: its selfadmin.py would hide the repository's own selfadmin package from every test file that
    # runs before one that puts the root first, so a test passed or failed by what shared its process
    for _name in sorted(set(os.listdir(_SKILLS_ROOT)) - {"self-admin"}):
        _dir = os.path.join(_SKILLS_ROOT, _name)
        if os.path.isdir(_dir) and _dir not in sys.path:
            sys.path.insert(0, _dir)

# Phase 4b: the graphiti-feeder lives outside openclaw/skills (it's a batch tool,
# not an agent skill). Add it so tests can `import feeder`.
_FEEDER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "graphiti-feeder"))
if os.path.isdir(_FEEDER_DIR) and _FEEDER_DIR not in sys.path:
    sys.path.insert(0, _FEEDER_DIR)

# graph-tools is an MCP server outside openclaw/skills; add it so tests can
# `import vault_search` (stdlib-only; server.py/engine.py need neo4j+mcp, not imported here).
_GRAPH_TOOLS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "graph-tools"))
if os.path.isdir(_GRAPH_TOOLS_DIR) and _GRAPH_TOOLS_DIR not in sys.path:
    sys.path.insert(0, _GRAPH_TOOLS_DIR)


# CI splits the suite into shards (.github/workflows/test.yml): PYTEST_SHARD=i/n keeps the tests of
# the files dealt to shard i. Whole files, so a module's fixtures and order stay as they are; every
# file lands in exactly one shard (tests/test_ci_changes.py). The files are dealt by their running
# time, longest first, each to the shard with the least so far: the shards end together. Dealt by a
# hash of the path, one shard of three held 354 s of tests and another 264. A file's time: the
# run's measured snapshot (SHARD_WEIGHTS, a file the plan wrote: the median of the last three
# nightly runs, scripts/ci-weights.py), else tests/shard-weights.json, else 1 s. Every shard of a
# run reads the same snapshot, so they deal alike; one named but unreadable stops the run.
_WEIGHTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shard-weights.json")


def weights():
    import json
    try:
        with open(_WEIGHTS, encoding="utf-8") as f:
            out = json.load(f)
    except FileNotFoundError:
        out = {}
    if os.environ.get("SHARD_WEIGHTS"):
        with open(os.environ["SHARD_WEIGHTS"], encoding="utf-8") as f:
            out.update(json.load(f))
    return out


def shards_of(paths, total):
    weights_ = weights()
    load = [0.0] * total
    out = {}
    for p in sorted({p.replace(os.sep, "/") for p in paths}, key=lambda p: (-weights_.get(p, 1.0), p)):
        i = min(range(total), key=lambda k: (load[k], k))
        load[i] += weights_.get(p, 1.0)
        out[p] = i + 1
    return out


def shard_of(path, total):
    import glob
    here = os.path.dirname(os.path.abspath(__file__))
    files = [os.path.relpath(f, os.path.dirname(here)) for f in glob.glob(os.path.join(here, "test_*.py"))]
    return shards_of(files + [path], total)[path.replace(os.sep, "/")]


def pytest_collection_modifyitems(config, items):
    spec = os.environ.get("PYTEST_SHARD", "")
    if not spec:
        return
    index, total = (int(x) for x in spec.split("/"))
    assert 1 <= index <= total, f"PYTEST_SHARD={spec}"
    import glob
    here = os.path.dirname(os.path.abspath(__file__))
    files = [os.path.relpath(f, os.path.dirname(here)) for f in glob.glob(os.path.join(here, "test_*.py"))]
    dealt = shards_of(files + [item.nodeid.split("::")[0] for item in items], total)
    keep, drop = [], []
    for item in items:
        (keep if dealt[item.nodeid.split("::")[0].replace(os.sep, "/")] == index else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


# Flaky tests (scripts/ci-quarantine.py): in CI a failed test runs again in the full tier (SUSLIK_TEST_RETRIES) and
# one passing on its retry is reported as flaky; a test listed in tests/quarantine.yml still runs, and its failure
# is reported, not failing the run. On a laptop neither: nothing is registered.
def pytest_configure(config):
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location(
        "ci_quarantine", os.path.join(os.path.dirname(here), "scripts", "ci-quarantine.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        plugin = module.pytest_plugin()
    except module.ListError as e:
        raise pytest.UsageError(f"tests/quarantine.yml: {e}") from None
    if plugin is not None:
        config.pluginmanager.register(plugin, "suslik-quarantine")


# The nightly full run records each test file's seconds (setup, call and teardown of its tests) for the measured
# shard weights (PYTEST_FILE_TIMES: the file to write; scripts/ci-weights.py).
_FILE_TIMES = {}


def pytest_runtest_logreport(report):
    if os.environ.get("PYTEST_FILE_TIMES"):
        name = report.nodeid.split("::")[0].replace(os.sep, "/")
        _FILE_TIMES[name] = _FILE_TIMES.get(name, 0.0) + report.duration


def pytest_sessionfinish(session, exitstatus):
    if os.environ.get("PYTEST_FILE_TIMES"):
        import json
        with open(os.environ["PYTEST_FILE_TIMES"], "w", encoding="utf-8") as f:
            json.dump({k: round(v, 1) for k, v in sorted(_FILE_TIMES.items())}, f, indent=0)
