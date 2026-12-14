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
    for _name in sorted(os.listdir(_SKILLS_ROOT)):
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
# time (tests/shard-weights.json, seconds, measured; a file not listed counts 1 s), longest first,
# each to the shard with the least so far: the shards end together. Dealt by a hash of the path,
# one shard of three held 354 s of tests and another 264.
_WEIGHTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shard-weights.json")

# One shard's budget, in the weights' seconds. The unit job stops at 20 minutes (.github/workflows/test.yml) and its
# setup (the interpreter, the locked requirements, the scratch graph) takes up to 5, so 15 are left for pytest. A
# shard of about 129 s of weight runs its pytest in 2 to 5 minutes on the busy CI box: a second of weight is 1 to 2.5 s
# there, and 15 min / 1.5 = 600 s. A run whose dealing puts more in a shard fails before any test runs.
SHARD_BUDGET_S = 600.0


def load_weights():
    import json
    try:
        with open(_WEIGHTS, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def shards_of(paths, total, weights=None):
    weights = load_weights() if weights is None else weights
    load = [0.0] * total
    out = {}
    for p in sorted({p.replace(os.sep, "/") for p in paths}, key=lambda p: (-weights.get(p, 1.0), p)):
        i = min(range(total), key=lambda k: (load[k], k))
        load[i] += weights.get(p, 1.0)
        out[p] = i + 1
    return out


def shard_of(path, total):
    import glob
    here = os.path.dirname(os.path.abspath(__file__))
    files = [os.path.relpath(f, os.path.dirname(here)) for f in glob.glob(os.path.join(here, "test_*.py"))]
    return shards_of(files + [path], total)[path.replace(os.sep, "/")]


def budget_errors(dealt, collected, total, weights, budget=SHARD_BUDGET_S):
    """What makes this dealing (file -> shard) of the files a run collected overrun a shard's budget: [] when nothing.
    Every shard is checked, not only this run's own, so each shard's job fails alike and names the same files."""
    w = {p: weights.get(p, 1.0) for p in {c.replace(os.sep, "/") for c in collected}}
    whole = sum(w.values())
    if whole / total > budget:
        return [f"the tests weigh {whole:.0f} s, {whole / total:.0f} s a shard: over one shard's budget of {budget:.0f} s"
                f" (tests/conftest.py SHARD_BUDGET_S); more shards needed (scripts/ci-changes.py SHARDS)"]
    errors = []
    for i in range(1, total + 1):
        mine = sorted((p for p in w if dealt[p] == i), key=lambda p: (-w[p], p))
        load = sum(w[p] for p in mine)
        if load > budget:
            heaviest = ", ".join(f"{p} ({w[p]:g} s)" for p in mine[:3])
            errors.append(f"shard {i}/{total} holds {load:.0f} s of tests, over one shard's budget of {budget:.0f} s"
                          f" (tests/conftest.py SHARD_BUDGET_S); its heaviest: {heaviest}. Split what is heaviest.")
    return errors


def pytest_collection_modifyitems(config, items):
    spec = os.environ.get("PYTEST_SHARD", "")
    if not spec:
        return
    index, total = (int(x) for x in spec.split("/"))
    assert 1 <= index <= total, f"PYTEST_SHARD={spec}"
    import glob
    here = os.path.dirname(os.path.abspath(__file__))
    files = [os.path.relpath(f, os.path.dirname(here)) for f in glob.glob(os.path.join(here, "test_*.py"))]
    collected = [item.nodeid.split("::")[0] for item in items]
    weights = load_weights()
    dealt = shards_of(files + collected, total, weights)
    errors = budget_errors(dealt, collected, total, weights)
    if errors:
        import pytest
        raise pytest.UsageError("\n".join(errors))
    keep, drop = [], []
    for item in items:
        (keep if dealt[item.nodeid.split("::")[0].replace(os.sep, "/")] == index else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


# What each file of a shard took (its tests' setup, call and teardown), against its weight. A file far slower than its
# weight, or heavy and not listed (it counts 1 s), deals the shards wrong. That is a warning (a GitHub annotation in
# CI), never a failure: the busy CI box alone swings times twice over, and the job's timeout and pytest.ini's per-test
# timeout are the hard stops. Each shard writes its times to $SHARD_DURATIONS; the unit job uploads them, and
# scripts/shard-weights.py --run RUN_ID refreshes tests/shard-weights.json from one run's.
SLOW_FACTOR, SLOW_MARGIN_S, UNLISTED_S = 2.0, 30.0, 30.0
_MEASURED = {}


def weight_warnings(measured, weights, budget=SHARD_BUDGET_S):
    """[(file, what is wrong)] for the files whose measured time says their weight deals them wrong."""
    out = []
    for f, m in sorted(measured.items()):
        w = weights.get(f)
        if m > budget:
            out.append((f, f"took {m:.0f} s, over one shard's budget of {budget:.0f} s on its own: split it"))
        elif w is None and m > UNLISTED_S:
            out.append((f, f"took {m:.0f} s and is not in tests/shard-weights.json, where it counts 1 s"))
        elif w is not None and m > SLOW_FACTOR * w and m > w + SLOW_MARGIN_S:
            out.append((f, f"took {m:.0f} s against its weight of {w:g} s in tests/shard-weights.json"))
    return out


def warning_lines(warnings, github):
    fix = "refresh the weights (scripts/shard-weights.py --run RUN_ID)"
    if github:
        return [f"::warning file={f},title=shard weight::{f} {what}; {fix}" for f, what in warnings]
    return [f"shard weight: {f} {what}; {fix}" for f, what in warnings]


def pytest_runtest_logreport(report):
    if os.environ.get("PYTEST_SHARD"):
        f = report.nodeid.split("::")[0].replace(os.sep, "/")
        _MEASURED[f] = _MEASURED.get(f, 0.0) + report.duration


def pytest_terminal_summary(terminalreporter):
    if not os.environ.get("PYTEST_SHARD") or not _MEASURED:
        return
    path = os.environ.get("SHARD_DURATIONS")
    if path:
        import json
        with open(path, "w", encoding="utf-8") as f:
            json.dump({k: round(v, 3) for k, v in sorted(_MEASURED.items())}, f, indent=0)
            f.write("\n")
    for line in warning_lines(weight_warnings(_MEASURED, load_weights()), os.environ.get("GITHUB_ACTIONS") == "true"):
        terminalreporter.write_line(line)
