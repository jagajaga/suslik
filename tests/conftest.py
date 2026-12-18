# SPDX-License-Identifier: AGPL-3.0-only
"""Make the custom skill modules importable from tests.

Test code lives at the project root (NOT under the bind-mounted ``openclaw/``
config dir) so it is never shipped into the runtime gateway container. Each
skill's script lives in its own skill dir under ``openclaw/skills/<name>/``; we
add every such dir to ``sys.path`` so tests can ``import query``/``import
capture`` etc.
"""

import os
import re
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


# The PR gate's shards (scripts/ci-changes.py GATE_SPECS): "gN/T" deals every test file but the mutant files, which
# it does not even collect; "mN/T" deals only the tests of the mutant files the run names (PYTEST_ADDOPTS), among
# themselves, test by test (_mutant_items).
# A plain "N/T" deals every file, as the full tier always has.
MUTANT_FILE = re.compile(r"(^|/)test_[^/]*mutant[^/]*\.py$")


def shard_spec(spec):
    """(kind, index, total) of a PYTEST_SHARD value: kind "" (every file), "g" (no mutant file) or "m" (mutant files)."""
    kind = spec[:1] if spec[:1] in ("g", "m") else ""
    index, total = (int(x) for x in spec[len(kind):].split("/"))
    assert 1 <= index <= total, f"PYTEST_SHARD={spec}"
    return kind, index, total


def _test_files(kind=""):
    import glob
    here = os.path.dirname(os.path.abspath(__file__))
    files = [os.path.relpath(f, os.path.dirname(here)).replace(os.sep, "/") for f in glob.glob(os.path.join(here, "test_*.py"))]
    if kind == "g":
        files = [f for f in files if not MUTANT_FILE.search(f)]
    return [] if kind == "m" else files


def shard_of(path, total, kind=""):
    return shards_of(_test_files(kind) + [path], total)[path.replace(os.sep, "/")]


def pytest_ignore_collect(collection_path, config):
    spec = os.environ.get("PYTEST_SHARD", "")
    if spec.startswith("g") and MUTANT_FILE.search(str(collection_path).replace(os.sep, "/")):
        return True
    return None


def _mutant_items(nodes, total):
    """The "m" shards' tests: (node id, file) pairs dealt by test, not by file, each an equal share of its file's
    weight, so that one long mutant file's chunks run in several shards side by side (18 Dec: one file held its
    shard 158 s). Every shard collects the same tests, so each deals them the same way."""
    w = weights()
    count = {}
    for _, f in nodes:
        count[f] = count.get(f, 0) + 1
    out, load = [[] for _ in range(total)], [0.0] * total
    for node, f in sorted(nodes, key=lambda n: (-w.get(n[1], 1.0) / count[n[1]], n[0])):
        i = min(range(total), key=lambda k: (load[k], k))
        out[i].append(node)
        load[i] += w.get(f, 1.0) / count[f]
    return out


def pytest_collection_modifyitems(config, items):
    spec = os.environ.get("PYTEST_SHARD", "")
    if not spec:
        return
    kind, index, total = shard_spec(spec)
    of = {item: item.nodeid.split("::")[0].replace(os.sep, "/") for item in items}
    for item, f in of.items():                   # "m": only the named mutant files, dealt among themselves; "g": none
        if kind == "m" and not MUTANT_FILE.search(f) or kind == "g" and MUTANT_FILE.search(f):
            of[item] = None
    if kind == "m":
        mine = set(_mutant_items([(item.nodeid, of[item]) for item in items if of[item]], total)[index - 1])
        keep = [item for item in items if item.nodeid in mine]
        drop = [item for item in items if item.nodeid not in mine]
    else:
        dealt = shards_of(_test_files(kind) + [f for f in of.values() if f], total)
        keep, drop = [], []
        for item in items:
            (keep if of[item] and dealt[of[item]] == index else drop).append(item)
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
